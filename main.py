"""
Bot nhạc Discord v3 - chạy tốt trên Render
- /play tìm bài -> hiện MENU chọn (chọn được nhiều bài), hoặc dán link / playlist
- Resolve stream lười + prefetch bài kế tiếp (nhanh, không gọi yt-dlp 2 lần)
- Tự phát hiện "báo đang phát nhưng không có tiếng" -> tự thử lại / chuyển nguồn SoundCloud
- Tự nối lại khi mất voice, tự rời khi vắng người / rảnh, chế độ 24/7
- Bảng điều khiển nút bấm, hàng chờ phân trang, seek, volume, loop, shuffle, /stats
Lưu ý: Discord chỉ cho 1 bot ở 1 phòng voice / 1 server -> bot dùng 1 player mỗi server.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import os
import random
import re
import shlex
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from threading import Thread
from urllib.parse import parse_qs, urlparse

import discord
import static_ffmpeg
import yt_dlp
from discord import app_commands
from discord.ext import commands
from flask import Flask, jsonify

static_ffmpeg.add_paths()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("musicbot")

# ============================================================
# 0. CẤU HÌNH (đổi bằng biến môi trường trên Render)
# ============================================================
def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default

IDLE_TIMEOUT = _int_env("IDLE_TIMEOUT", 180)        # giây rảnh rồi tự rời
ALONE_TIMEOUT = _int_env("ALONE_TIMEOUT", 60)       # giây bot ở một mình rồi tự rời
MAX_QUEUE = _int_env("MAX_QUEUE", 300)
MAX_PLAYLIST = _int_env("MAX_PLAYLIST", 100)
STREAM_TTL = _int_env("STREAM_TTL", 1200)           # giây coi stream URL còn "tươi"
DEFAULT_VOLUME = _int_env("DEFAULT_VOLUME", 70)
DEV_GUILD_ID = _int_env("DEV_GUILD_ID", 0)          # đặt ID server để sync lệnh tức thì khi test
YT_CLIENTS = [c.strip() for c in os.environ.get("YTDL_YT_CLIENTS", "web_safari,web").split(",") if c.strip()]
START_TIME = time.time()

COLOR_MAIN = 0x5865F2
COLOR_OK = 0x57F287
COLOR_WARN = 0xFEE75C
COLOR_ERR = 0xED4245
PLATFORM_EMOJI = {"YouTube": "🔴", "SoundCloud": "🟠", "Bandcamp": "🔵", "Mixcloud": "🟣", "Twitch": "🟪", "Vimeo": "🔷"}
LOOP_LABELS = {"off": "Tắt", "track": "Lặp 1 bài", "queue": "Lặp hàng chờ"}

# ============================================================
# 1. COOKIE / PROXY
# ============================================================
def setup_cookie_file() -> str | None:
    env_path = os.environ.get("YTDL_COOKIES_FILE", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path
    b64_raw = os.environ.get("YTDL_COOKIES_B64", "").strip()
    if b64_raw:
        try:
            decoded = base64.b64decode(re.sub(r"\s+", "", b64_raw), validate=True)
            tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False)
            tmp.write(decoded)
            tmp.close()
            return tmp.name
        except Exception as e:
            log.error("Lỗi giải mã YTDL_COOKIES_B64: %s", e)
    return None

COOKIE_FILE = setup_cookie_file()
MANUAL_PROXY = os.environ.get("YTDL_PROXY", "").strip() or None

# ============================================================
# 2. TIỆN ÍCH
# ============================================================
def trunc(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"

def esc(s: str) -> str:
    return discord.utils.escape_markdown(s or "")

def fmt_time(seconds: int | float | None) -> str:
    if not seconds or seconds < 0:
        return "LIVE"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def parse_time(text: str) -> int | None:
    text = text.strip()
    try:
        if ":" in text:
            total = 0
            for part in text.split(":"):
                total = total * 60 + int(part)
            return total
        return int(text)
    except ValueError:
        return None

def progress_bar(elapsed: int, total: int | None, width: int = 16) -> str:
    if not total:
        return "🔴 LIVE"
    pos = int(min(max(elapsed / total, 0), 1) * width)
    return "▬" * pos + "🔘" + "▬" * (width - pos)

def clean_err(exc: BaseException | str) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = re.sub(r"^ERROR:\s*", "", msg)
    return re.sub(r"\s+", " ", msg)

def friendly_error(exc: BaseException) -> str:
    msg = clean_err(exc)
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube chặn IP server (cần cookie, hoặc dùng nguồn SoundCloud)"
    if "429" in low or "too many requests" in low:
        return "Bị giới hạn tốc độ (HTTP 429), thử lại sau ít phút"
    if "private video" in low:
        return "Video ở chế độ riêng tư"
    if "unavailable" in low:
        return "Video không khả dụng"
    if isinstance(exc, asyncio.TimeoutError) or "timed out" in low:
        return "Hết thời gian chờ nguồn nhạc"
    return trunc(msg, 180)

def rss_mb() -> float | None:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return None

# ============================================================
# 3. YT-DLP
# ============================================================
YTDL_SEM = asyncio.Semaphore(3)  # tránh quá tải CPU/RAM trên Render
HEADER_WHITELIST = ("User-Agent", "Referer", "Origin", "Cookie", "Accept-Language")

def ytdl_opts(*, flat: bool | str = False, noplaylist: bool = True, yt: bool = True, loose: bool = False) -> dict:
    o: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": noplaylist,
        "skip_download": True,
        "socket_timeout": 10,
        "retries": 2,
        "fragment_retries": 2,
        "source_address": "0.0.0.0",
        "cachedir": False,
    }
    if flat:
        o["extract_flat"] = flat
    elif not loose:
        # ưu tiên stream http thường, tránh HLS (m3u8) hay làm ffmpeg im lặng
        o["format"] = "bestaudio[protocol^=http]/bestaudio/best"
    if yt and YT_CLIENTS:
        o["extractor_args"] = {"youtube": {"player_client": YT_CLIENTS}}
    if COOKIE_FILE:
        o["cookiefile"] = COOKIE_FILE
    if MANUAL_PROXY:
        o["proxy"] = MANUAL_PROXY
    return o

def _ytdl_sync(target: str, flat, noplaylist: bool, yt: bool) -> dict | None:
    try:
        with yt_dlp.YoutubeDL(ytdl_opts(flat=flat, noplaylist=noplaylist, yt=yt)) as ydl:
            return ydl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as e:
        if "requested format is not available" in str(e).lower() and not flat:
            with yt_dlp.YoutubeDL(ytdl_opts(flat=flat, noplaylist=noplaylist, yt=yt, loose=True)) as ydl:
                return ydl.extract_info(target, download=False)
        raise

async def run_ytdl(target: str, *, flat: bool | str = False, noplaylist: bool = True, yt: bool = True) -> dict | None:
    async with YTDL_SEM:
        return await asyncio.wait_for(asyncio.to_thread(_ytdl_sync, target, flat, noplaylist, yt), timeout=45)

def detect_platform(extractor: str | None, url: str) -> str:
    ext, u = (extractor or "").lower(), (url or "").lower()
    for name, keys in (
        ("YouTube", ("youtube", "youtu.be")),
        ("SoundCloud", ("soundcloud",)),
        ("Bandcamp", ("bandcamp",)),
        ("Mixcloud", ("mixcloud",)),
        ("Twitch", ("twitch",)),
        ("Vimeo", ("vimeo",)),
    ):
        if any(k in ext or k in u for k in keys):
            return name
    return "Direct Audio" if "generic" in ext else (extractor or "Web")

def is_yt_url(url: str) -> bool:
    u = url.lower()
    return "youtube.com" in u or "youtu.be" in u

def is_playlist_url(url: str) -> bool:
    p = urlparse(url)
    host, path, qs = p.netloc.lower(), p.path.lower(), parse_qs(p.query)
    if "youtube" in host:
        return path.startswith("/playlist") or ("list" in qs and "v" not in qs)
    if "soundcloud" in host:
        return "/sets/" in path
    if "bandcamp" in host:
        return "/album/" in path
    return False

# ============================================================
# 4. TRACK
# ============================================================
@dataclass
class Track:
    title: str
    url: str
    platform: str
    duration: int | None
    requester: str = ""
    requester_id: int = 0
    thumbnail: str | None = None
    uploader: str | None = None
    stream_url: str | None = None
    headers: dict = field(default_factory=dict)
    resolved_at: float = 0.0
    fails: int = 0
    error: str = ""

    @property
    def stream_fresh(self) -> bool:
        return bool(self.stream_url) and (time.monotonic() - self.resolved_at) < STREAM_TTL

    def apply_stream(self, info: dict) -> None:
        url = info.get("url")
        if not url:
            fmts = info.get("formats") or []
            audio = [f for f in fmts if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
            anyf = [f for f in fmts if f.get("acodec") != "none" and f.get("url")]
            pick = audio or anyf
            url = pick[-1]["url"] if pick else None
        if not url:
            raise RuntimeError("Không lấy được stream URL")
        self.stream_url = url
        self.headers = {k: v for k, v in (info.get("http_headers") or {}).items() if k in HEADER_WHITELIST}
        self.resolved_at = time.monotonic()
        if info.get("duration") and not self.duration:
            self.duration = int(info["duration"])
        if info.get("title") and (not self.title or self.title == "Không rõ tiêu đề"):
            self.title = info["title"]
        if info.get("thumbnail") and not self.thumbnail:
            self.thumbnail = info["thumbnail"]

def entry_to_track(e: dict, fallback_url: str | None = None) -> Track | None:
    ie = e.get("ie_key") or e.get("extractor_key") or e.get("extractor") or ""
    url = e.get("webpage_url") or e.get("original_url") or fallback_url or e.get("url")
    if (not url or not str(url).startswith("http")) and e.get("id") and ie.lower().startswith("youtube"):
        url = f"https://www.youtube.com/watch?v={e['id']}"
    if not url or not str(url).startswith("http"):
        return None
    thumb = e.get("thumbnail")
    if not thumb and e.get("thumbnails"):
        thumb = e["thumbnails"][-1].get("url")
    live = e.get("is_live") or e.get("live_status") == "is_live"
    dur = e.get("duration")
    return Track(
        title=e.get("title") or "Không rõ tiêu đề",
        url=url,
        platform=detect_platform(ie, url),
        duration=None if live or not dur else int(dur),
        thumbnail=thumb,
        uploader=e.get("uploader") or e.get("channel"),
    )

async def resolve_stream(track: Track) -> None:
    info = await run_ytdl(track.url, yt=is_yt_url(track.url))
    if not info:
        raise RuntimeError("Không nhận được dữ liệu từ nguồn")
    if info.get("entries"):
        info = next((e for e in info["entries"] if e), None) or info
    track.apply_stream(info)

# --- tìm kiếm có cache ---
_search_cache: dict[tuple[str, str], tuple[float, list[Track]]] = {}

async def _search_one(prefix: str, query: str, n: int) -> list[Track]:
    info = await run_ytdl(f"{prefix}{n}:{query}", flat=True, yt=(prefix == "ytsearch"))
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        t = entry_to_track(e)
        if t:
            out.append(t)
    return out

async def search_tracks(query: str, mode: str, requester: str, requester_id: int) -> tuple[list[Track], str]:
    key = (mode, query.lower())
    cached = _search_cache.get(key)
    if cached and time.time() - cached[0] < 600:
        base = cached[1]
        note = ""
    else:
        plan = {
            "youtube": [("ytsearch", 10)],
            "soundcloud": [("scsearch", 10)],
        }.get(mode, [("ytsearch", 5), ("scsearch", 5)])
        results = await asyncio.gather(*[_search_one(p, query, n) for p, n in plan], return_exceptions=True)
        base, errs = [], []
        for (prefix, _), r in zip(plan, results):
            label = "YouTube" if prefix == "ytsearch" else "SoundCloud"
            if isinstance(r, BaseException):
                log.warning("Search %s lỗi: %s", label, r)
                errs.append(f"{label}: {friendly_error(r)}")
            else:
                base.extend(r)
        note = " | ".join(errs)
        if base:
            if len(_search_cache) > 100:
                _search_cache.clear()
            _search_cache[key] = (time.time(), base)
    if not base:
        return [], f"❌ Không tìm thấy kết quả cho `{trunc(query, 60)}`.\n{note}".strip()
    fresh = [dataclasses.replace(t, requester=requester, requester_id=requester_id, headers={}) for t in base]
    return fresh, note

async def load_url(url: str, requester: str, requester_id: int) -> tuple[list[Track], str | None]:
    playlist = is_playlist_url(url)
    info = await run_ytdl(url, flat="in_playlist" if playlist else False, noplaylist=not playlist, yt=is_yt_url(url))
    if not info:
        raise RuntimeError("Không nhận được dữ liệu từ nguồn")
    if info.get("entries") is not None:
        tracks = []
        for e in [x for x in info["entries"] if x][:MAX_PLAYLIST]:
            t = entry_to_track(e)
            if t:
                t.requester, t.requester_id = requester, requester_id
                tracks.append(t)
        if not tracks:
            raise RuntimeError("Playlist trống hoặc không đọc được")
        return tracks, info.get("title") or "Playlist"
    t = entry_to_track(info, fallback_url=url)
    if not t:
        raise RuntimeError("Không đọc được thông tin bài hát")
    t.requester, t.requester_id = requester, requester_id
    try:
        t.apply_stream(info)  # đã có stream sẵn -> không cần resolve lần nữa
    except Exception:
        pass
    return [t], None

# ============================================================
# 5. PLAYER (mỗi server 1 player)
# ============================================================
players: dict[int, "GuildPlayer"] = {}

class GuildPlayer:
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.vc: discord.VoiceClient | None = None
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.loop_mode = "off"
        self.volume = DEFAULT_VOLUME
        self.stay_247 = False
        self.text_channel: discord.abc.Messageable | None = None
        self.panel: discord.Message | None = None

        self.started_at: float | None = None
        self.paused_at: float | None = None
        self.total_paused = 0.0
        self.offset = 0

        self.wakeup = asyncio.Event()
        self.next_event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._prefetch_task: asyncio.Task | None = None
        self._alone_task: asyncio.Task | None = None
        self._skipped = False
        self._seek_to: int | None = None
        self._destroyed = False

    # ---------- trạng thái ----------
    def elapsed(self) -> int:
        if self.started_at is None:
            return 0
        ref = self.paused_at if self.paused_at is not None else time.monotonic()
        return max(0, int(self.offset + ref - self.started_at - self.total_paused))

    def is_playing(self) -> bool:
        return bool(self.vc and self.vc.is_connected() and self.vc.is_playing())

    def is_paused(self) -> bool:
        return bool(self.vc and self.vc.is_connected() and self.vc.is_paused())

    # ---------- điều khiển ----------
    def pause(self) -> None:
        if self.vc and self.vc.is_playing():
            self.vc.pause()
            self.paused_at = time.monotonic()

    def resume(self) -> None:
        if self.vc and self.vc.is_paused():
            self.vc.resume()
            if self.paused_at is not None:
                self.total_paused += time.monotonic() - self.paused_at
                self.paused_at = None

    def skip(self) -> None:
        self._skipped = True
        if self.vc:
            self.vc.stop()

    def seek(self, seconds: int) -> None:
        self._seek_to = max(0, seconds)
        if self.vc:
            self.vc.stop()

    def set_volume(self, value: int) -> None:
        self.volume = max(1, min(150, value))
        if self.vc and isinstance(self.vc.source, discord.PCMVolumeTransformer):
            self.vc.source.volume = self.volume / 100

    def ensure_task(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    # ---------- kết nối voice ----------
    async def connect(self, channel: discord.VoiceChannel | discord.StageChannel) -> str | None:
        vc = self.guild.voice_client or self.vc
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                if self.current is not None or self.queue:
                    return f"❌ Bot đang phát nhạc ở {vc.channel.mention}. Hãy vào phòng đó hoặc dùng `/stop` trước."
                await vc.move_to(channel)
            self.vc = vc  # type: ignore[assignment]
            return None
        if vc:
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
        last = ""
        for attempt in range(1, 4):
            try:
                self.vc = await channel.connect(timeout=30.0, reconnect=True, self_deaf=False)
                if isinstance(channel, discord.StageChannel):
                    try:
                        await self.guild.me.edit(suppress=False)
                    except Exception:
                        pass
                return None
            except Exception as e:
                last = f"{e.__class__.__name__}: {trunc(clean_err(e), 120)}"
                log.warning("Voice connect lần %d lỗi: %s", attempt, last)
                v = self.guild.voice_client
                if v:
                    try:
                        await v.disconnect(force=True)
                    except Exception:
                        pass
                await asyncio.sleep(2)
        return (
            f"❌ Không vào được {channel.mention}.\n`{last}`\n"
            "Kiểm tra quyền **Connect/Speak**, và đảm bảo đã cài `discord.py[voice]>=2.7.0` + `davey`."
        )

    # ---------- vòng lặp phát ----------
    async def _run(self) -> None:
        try:
            while not self._destroyed:
                if not self.queue:
                    self.current = None
                    self.started_at = None
                    await self._delete_panel()
                    if self.stay_247:
                        await self.wakeup.wait()
                    else:
                        try:
                            await asyncio.wait_for(self.wakeup.wait(), IDLE_TIMEOUT)
                        except asyncio.TimeoutError:
                            await self.notify("👋 Không có nhạc trong một lúc, bot tự rời phòng.")
                            break
                    self.wakeup.clear()
                    continue

                track = self.queue.pop(0)
                self.current = track
                self.started_at = None
                self._skipped = False
                ok = await self._play_track(track)
                if self._destroyed:
                    break
                if ok:
                    if self.loop_mode == "track" and not self._skipped:
                        self.queue.insert(0, track)
                    elif self.loop_mode == "queue":
                        self.queue.append(track)
            await self.destroy()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("Player loop lỗi: %s", traceback.format_exc())
            await self.notify(f"❌ Lỗi nghiêm trọng của player: `{trunc(clean_err(e), 200)}`")
            await self.destroy()

    async def _ensure_stream(self, track: Track) -> bool:
        if track.stream_fresh:
            return True
        try:
            await resolve_stream(track)
            return True
        except Exception as e:
            track.error = friendly_error(e)
            log.warning("Resolve %s lỗi: %s", track.url, e)
        # YouTube hỏng -> thử tìm đúng bài trên SoundCloud
        if track.platform == "YouTube":
            try:
                alts = await _search_one("scsearch", track.title, 1)
                if alts:
                    track.url, track.platform = alts[0].url, "SoundCloud"
                    track.uploader = alts[0].uploader or track.uploader
                    await resolve_stream(track)
                    await self.notify(f"🔁 YouTube lỗi, đã chuyển **{esc(track.title)}** sang SoundCloud.")
                    return True
            except Exception as e:
                track.error += f" | SoundCloud: {friendly_error(e)}"
        return False

    def _make_source(self, track: Track, offset: int, errfile) -> discord.PCMVolumeTransformer:
        before = ["-nostdin", "-reconnect 1", "-reconnect_streamed 1", "-reconnect_delay_max 5", "-loglevel warning"]
        if track.headers:
            hdr = "".join(f"{k}: {v}\r\n" for k, v in track.headers.items())
            before.append("-headers " + shlex.quote(hdr))
        if offset > 0:
            before.append(f"-ss {int(offset)}")
        src = discord.FFmpegPCMAudio(
            track.stream_url, before_options=" ".join(before), options="-vn", stderr=errfile
        )
        return discord.PCMVolumeTransformer(src, volume=self.volume / 100)

    def _after(self, error: BaseException | None) -> None:
        if error:
            log.warning("after() nhận lỗi: %s", error)
        self.bot.loop.call_soon_threadsafe(self.next_event.set)

    async def _wait_reconnect(self) -> bool:
        for _ in range(10):
            if self.vc and self.vc.is_connected():
                return True
            await asyncio.sleep(1)
        return False

    async def _play_track(self, track: Track) -> bool:
        """True = phát xong bình thường (hoặc bị skip). False = lỗi."""
        start_offset = 0
        resumes = 0
        first = True
        while not self._destroyed:
            if not await self._ensure_stream(track):
                await self.notify(f"⚠️ Bỏ qua **{esc(track.title)}**: {track.error or 'không lấy được stream'}")
                return False
            if self._skipped:
                return True
            if not self.vc or not self.vc.is_connected():
                if not await self._wait_reconnect():
                    await self.destroy()
                    return False

            self._seek_to = None
            self.next_event.clear()
            errfile = tempfile.TemporaryFile()
            try:
                source = self._make_source(track, start_offset, errfile)
                self.vc.play(source, after=self._after)  # type: ignore[union-attr]
            except Exception as e:
                errfile.close()
                track.error = friendly_error(e)
                await self.notify(f"⚠️ Lỗi FFmpeg/voice với **{esc(track.title)}**: `{track.error}`")
                return False

            self.started_at = time.monotonic()
            self.offset = start_offset
            self.paused_at = None
            self.total_paused = 0.0
            if first:
                first = False
                asyncio.create_task(self.send_panel())
            self._prefetch_next()

            await self.next_event.wait()

            end_elapsed = self.elapsed()
            played = end_elapsed - start_offset
            try:
                errfile.seek(0)
                ff_err = errfile.read()[-400:].decode("utf-8", "ignore").strip()
            except Exception:
                ff_err = ""
            finally:
                errfile.close()

            if self._destroyed:
                return False
            if self._seek_to is not None:
                start_offset = self._seek_to
                continue
            if self._skipped:
                return True

            if not self.vc or not self.vc.is_connected():
                if not await self._wait_reconnect():
                    await self.destroy()
                    return False
                resumes += 1
                if resumes > 3:
                    return False
                start_offset = end_elapsed
                continue

            dur = track.duration
            if played < 3 and (dur is None or dur - start_offset > 10):
                # báo phát nhưng thực chất FFmpeg chết ngay -> không có tiếng
                log.warning("Phát lỗi sớm (%s). ffmpeg: %s", track.url, ff_err)
                track.stream_url = None
                track.fails += 1
                if track.fails <= 1:
                    await self.notify(f"🔄 **{esc(track.title)}** không phát được, đang thử lại với stream mới...")
                    self.queue.insert(0, track)
                else:
                    await self.notify(
                        f"⚠️ Bỏ qua **{esc(track.title)}**: FFmpeg không đọc được stream.\n`{trunc(ff_err or 'không có log', 250)}`"
                    )
                return False
            if dur and end_elapsed < dur - 8 and resumes < 3:
                # stream bị đứt giữa chừng -> phát tiếp từ chỗ đứt
                resumes += 1
                track.stream_url = None
                start_offset = end_elapsed
                continue
            return True
        return False

    def _prefetch_next(self) -> None:
        if self._prefetch_task and not self._prefetch_task.done():
            return
        if not self.queue or self.queue[0].stream_fresh:
            return
        nxt = self.queue[0]

        async def _go() -> None:
            try:
                await resolve_stream(nxt)
            except Exception:
                pass

        self._prefetch_task = asyncio.create_task(_go())

    # ---------- chờ vắng người ----------
    def on_humans_changed(self, count: int) -> None:
        if count == 0 and not self.stay_247:
            if not self._alone_task or self._alone_task.done():
                self._alone_task = asyncio.create_task(self._alone_countdown())
        elif count > 0 and self._alone_task:
            self._alone_task.cancel()
            self._alone_task = None

    async def _alone_countdown(self) -> None:
        await asyncio.sleep(ALONE_TIMEOUT)
        if self.vc and self.vc.channel and not any(not m.bot for m in self.vc.channel.members):
            await self.notify(f"👋 Không còn ai trong **{self.vc.channel.name}**, bot đã tự rời.")
            await self.destroy()

    # ---------- giao tiếp ----------
    async def notify(self, text: str) -> None:
        if self.text_channel:
            try:
                await self.text_channel.send(trunc(text, 1900))
            except Exception:
                pass

    def now_embed(self) -> discord.Embed:
        t = self.current
        paused = self.is_paused()
        e = discord.Embed(color=COLOR_WARN if paused else COLOR_MAIN, title="⏸️ Tạm dừng" if paused else "🎶 Đang phát")
        if not t:
            e.description = "Không có bài nào."
            return e
        e.description = f"### [{esc(trunc(t.title, 150))}]({t.url})"
        e.add_field(
            name="Tiến độ",
            value=f"`{fmt_time(self.elapsed())}` {progress_bar(self.elapsed(), t.duration)} `{fmt_time(t.duration)}`",
            inline=False,
        )
        e.add_field(name="Nguồn", value=f"{PLATFORM_EMOJI.get(t.platform, '🎵')} {t.platform}", inline=True)
        e.add_field(name="Yêu cầu bởi", value=esc(t.requester) or "?", inline=True)
        e.add_field(name="Âm lượng", value=f"{self.volume}%", inline=True)
        e.add_field(name="Lặp", value=LOOP_LABELS[self.loop_mode], inline=True)
        e.add_field(name="Hàng chờ", value=f"{len(self.queue)} bài", inline=True)
        e.add_field(name="24/7", value="Bật" if self.stay_247 else "Tắt", inline=True)
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)
        if t.uploader:
            e.set_footer(text=f"{t.uploader}")
        return e

    async def send_panel(self) -> None:
        await self._delete_panel()
        if not self.text_channel or self._destroyed or not self.current:
            return
        try:
            self.panel = await self.text_channel.send(embed=self.now_embed(), view=ControlView(self.guild.id))
        except Exception as e:
            log.warning("Không gửi được panel: %s", e)

    async def refresh_panel(self) -> None:
        if self.panel and self.current:
            try:
                await self.panel.edit(embed=self.now_embed())
            except discord.HTTPException:
                self.panel = None

    async def _delete_panel(self) -> None:
        if self.panel:
            try:
                await self.panel.delete()
            except Exception:
                pass
            self.panel = None

    async def destroy(self, *, disconnect: bool = True) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        if players.get(self.guild.id) is self:
            players.pop(self.guild.id, None)
        self.queue.clear()
        self.current = None
        for t in (self._alone_task, self._prefetch_task):
            if t and not t.done():
                t.cancel()
        if self._task and self._task is not asyncio.current_task() and not self._task.done():
            self._task.cancel()
        vc = self.vc or self.guild.voice_client
        if vc:
            try:
                vc.stop()
                if disconnect:
                    await vc.disconnect(force=True)
            except Exception:
                pass
        self.vc = None
        await self._delete_panel()

def queue_embed(p: GuildPlayer, page: int) -> tuple[discord.Embed, int]:
    per = 10
    pages = max(1, (len(p.queue) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    e = discord.Embed(color=COLOR_MAIN, title="📜 Hàng chờ")
    if p.current:
        e.add_field(
            name="Đang phát",
            value=f"{PLATFORM_EMOJI.get(p.current.platform, '🎵')} {esc(trunc(p.current.title, 80))} `{fmt_time(p.current.duration)}`",
            inline=False,
        )
    if p.queue:
        lines = []
        for i, t in enumerate(p.queue[page * per : page * per + per], start=page * per + 1):
            lines.append(
                f"`{i}.` {PLATFORM_EMOJI.get(t.platform, '🎵')} {esc(trunc(t.title, 60))} `{fmt_time(t.duration)}` — *{esc(t.requester)}*"
            )
        e.description = "\n".join(lines)
        total = sum(t.duration or 0 for t in p.queue)
        e.set_footer(text=f"Trang {page + 1}/{pages} • {len(p.queue)} bài • ~{fmt_time(total)} • Lặp: {LOOP_LABELS[p.loop_mode]}")
    else:
        e.description = "*Hàng chờ trống.*"
        e.set_footer(text=f"Lặp: {LOOP_LABELS[p.loop_mode]}")
    return e, page

# ============================================================
# 6. BOT + HELPERS CHO LỆNH
# ============================================================
class MusicBot(commands.Bot):
    async def setup_hook(self) -> None:
        try:
            if DEV_GUILD_ID:
                g = discord.Object(id=DEV_GUILD_ID)
                self.tree.copy_global_to(guild=g)
                n = await self.tree.sync(guild=g)
            else:
                n = await self.tree.sync()
            log.info("Đã sync %d lệnh slash", len(n))
        except Exception as e:
            log.error("Sync lệnh lỗi: %s", e)

    async def close(self) -> None:
        for p in list(players.values()):
            await p.destroy()
        await super().close()

intents = discord.Intents.default()
bot = MusicBot(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
tree = bot.tree

async def reply(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = False,
):
    kw: dict = {"ephemeral": ephemeral}
    if content is not None:
        kw["content"] = trunc(content, 1900)
    if embed is not None:
        kw["embed"] = embed
    if view is not None:
        kw["view"] = view
    if interaction.response.is_done():
        return await interaction.followup.send(**kw)
    await interaction.response.send_message(**kw)
    return None

def voice_check(user, p: GuildPlayer) -> str | None:
    if not isinstance(user, discord.Member) or not user.voice or not user.voice.channel:
        return "❌ Bạn cần vào phòng voice trước."
    if not p.vc or user.voice.channel.id != p.vc.channel.id:
        return f"❌ Bạn cần ở cùng phòng voice với bot ({p.vc.channel.mention})." if p.vc else "❌ Bot chưa kết nối voice."
    return None

async def guard(interaction: discord.Interaction, *, same_channel: bool = True) -> GuildPlayer | None:
    p = players.get(interaction.guild_id) if interaction.guild_id else None
    if not p or p._destroyed or not p.vc or not p.vc.is_connected():
        await reply(interaction, "❌ Bot hiện không phát nhạc trong server này.", ephemeral=True)
        return None
    if same_channel:
        err = voice_check(interaction.user, p)
        if err:
            await reply(interaction, err, ephemeral=True)
            return None
    return p

async def do_enqueue(
    interaction: discord.Interaction,
    tracks: list[Track],
    *,
    top: bool = False,
    playlist_title: str | None = None,
) -> discord.Embed | str:
    guild, user = interaction.guild, interaction.user
    if not guild or not isinstance(user, discord.Member) or not user.voice or not user.voice.channel:
        return "❌ Bạn cần vào một phòng voice trước."
    channel = user.voice.channel
    perms = channel.permissions_for(guild.me)
    if not perms.connect or not perms.speak:
        return f"❌ Bot thiếu quyền **Connect / Speak** ở {channel.mention}."

    created = False
    p = players.get(guild.id)
    if not p or p._destroyed:
        p = GuildPlayer(bot, guild)
        players[guild.id] = p
        created = True
    p.text_channel = interaction.channel
    err = await p.connect(channel)
    if err:
        if created:
            await p.destroy()
        return err

    room = MAX_QUEUE - len(p.queue)
    if room <= 0:
        return f"❌ Hàng chờ đã đầy ({MAX_QUEUE} bài)."
    tracks = tracks[:room]

    starts_now = p.current is None and not p.queue
    before = len(p.queue)
    if top:
        p.queue[0:0] = tracks
    else:
        p.queue.extend(tracks)
    p.ensure_task()
    p.wakeup.set()
    if p.current is not None:
        p._prefetch_next()
    me_vs = guild.me.voice
    if me_vs and (me_vs.mute or me_vs.suppress):
        await p.notify(
            f"🔇 Bot đang bị **tắt tiếng** ở {channel.mention} (server mute hoặc Stage). "
            "Hãy bỏ mute cho bot (chuột phải/nhấn giữ bot > Tắt tiếng máy chủ) rồi dùng lại."
        )

    if len(tracks) == 1:
        t = tracks[0]
        pos = 1 if top else before + 1
        e = discord.Embed(
            color=COLOR_OK,
            title="🎶 Chuẩn bị phát" if starts_now else f"✅ Đã thêm vào hàng chờ #{pos}",
            description=f"**[{esc(trunc(t.title, 150))}]({t.url})**",
        )
        e.add_field(name="Nguồn", value=f"{PLATFORM_EMOJI.get(t.platform, '🎵')} {t.platform}", inline=True)
        e.add_field(name="Thời lượng", value=fmt_time(t.duration), inline=True)
        e.add_field(name="Phòng", value=channel.mention, inline=True)
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)
        e.set_footer(text=f"Yêu cầu bởi {t.requester}")
        return e
    e = discord.Embed(
        color=COLOR_OK,
        title=f"✅ Đã thêm {len(tracks)} bài",
        description=f"Từ **{esc(playlist_title or 'danh sách chọn')}** vào {channel.mention}",
    )
    return e

# ---------- MENU CHỌN BÀI ----------
class SearchView(discord.ui.View):
    def __init__(self, user_id: int, results: list[Track], top: bool):
        super().__init__(timeout=60)
        self.user_id = user_id
        self.results = results
        self.top = top
        self.message: discord.Message | None = None
        options = [
            discord.SelectOption(
                label=trunc(f"{i + 1}. {t.title}", 100),
                value=str(i),
                description=trunc(f"{t.platform} · {t.uploader or '?'} · {fmt_time(t.duration)}", 100),
                emoji=PLATFORM_EMOJI.get(t.platform, "🎵"),
            )
            for i, t in enumerate(results[:25])
        ]
        self.select = discord.ui.Select(
            placeholder="Chọn 1 hoặc nhiều bài để phát...",
            min_values=1,
            max_values=len(options),
            options=options,
        )
        self.select.callback = self.on_select  # type: ignore[assignment]
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ Menu này của người khác.", ephemeral=True)
            return False
        return True

    async def on_select(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        picks = [self.results[int(v)] for v in self.select.values]
        result = await do_enqueue(interaction, picks, top=self.top)
        try:
            if isinstance(result, str):
                await interaction.edit_original_response(content=result, embed=None, view=None)
            else:
                await interaction.edit_original_response(content=None, embed=result, view=None)
        except discord.HTTPException:
            pass
        self.stop()

    @discord.ui.button(label="Hủy", emoji="❌", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="Đã hủy chọn bài.", embed=None, view=None)
        self.stop()

    async def on_timeout(self) -> None:
        if self.message:
            try:
                await self.message.edit(content="⌛ Hết thời gian chọn bài.", embed=None, view=None)
            except discord.HTTPException:
                pass

def search_embed(query: str, results: list[Track], note: str) -> discord.Embed:
    lines = [
        f"`{i}.` {PLATFORM_EMOJI.get(t.platform, '🎵')} **{esc(trunc(t.title, 70))}** — {esc(trunc(t.uploader or '?', 25))} `{fmt_time(t.duration)}`"
        for i, t in enumerate(results, 1)
    ]
    e = discord.Embed(color=COLOR_MAIN, title=f"🔎 Kết quả cho: {trunc(query, 60)}", description="\n".join(lines))
    foot = "Chọn bài ở menu bên dưới (chọn được nhiều bài) • hết hạn sau 60 giây"
    if note:
        foot = f"⚠️ {trunc(note, 150)}\n{foot}"
    e.set_footer(text=foot)
    return e

# ---------- BẢNG NÚT ----------
class ControlView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id

    @discord.ui.button(emoji="⏯️", style=discord.ButtonStyle.secondary, row=0)
    async def b_pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        await interaction.response.defer()
        if p.is_paused():
            p.resume()
        else:
            p.pause()
        await p.refresh_panel()

    @discord.ui.button(emoji="⏭️", style=discord.ButtonStyle.primary, row=0)
    async def b_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        await interaction.response.defer()
        p.skip()

    @discord.ui.button(emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def b_loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        order = ["off", "track", "queue"]
        p.loop_mode = order[(order.index(p.loop_mode) + 1) % 3]
        await interaction.response.defer()
        await p.refresh_panel()

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def b_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        if len(p.queue) < 2:
            return await interaction.response.send_message("❌ Cần ít nhất 2 bài chờ để trộn.", ephemeral=True)
        random.shuffle(p.queue)
        await interaction.response.defer()
        await p.refresh_panel()

    @discord.ui.button(emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def b_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        await interaction.response.send_message(f"⏹️ {interaction.user.display_name} đã dừng nhạc và bot rời phòng.")
        await p.destroy()

    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def b_vol_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        p.set_volume(p.volume - 10)
        await interaction.response.defer()
        await p.refresh_panel()

    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def b_vol_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = await guard(interaction)
        if not p:
            return
        p.set_volume(p.volume + 10)
        await interaction.response.defer()
        await p.refresh_panel()

    @discord.ui.button(label="Hàng chờ", emoji="📜", style=discord.ButtonStyle.secondary, row=1)
    async def b_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        p = players.get(self.guild_id)
        if not p:
            return await interaction.response.send_message("📭 Không có hàng chờ.", ephemeral=True)
        e, page = queue_embed(p, 0)
        await interaction.response.send_message(embed=e, view=QueueView(self.guild_id, page), ephemeral=True)

class QueueView(discord.ui.View):
    def __init__(self, guild_id: int, page: int = 0):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.page = page

    async def _show(self, interaction: discord.Interaction) -> None:
        p = players.get(self.guild_id)
        if not p:
            return await interaction.response.edit_message(content="📭 Không còn hàng chờ.", embed=None, view=None)
        e, self.page = queue_embed(p, self.page)
        await interaction.response.edit_message(embed=e, view=self)

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        await self._show(interaction)

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        await self._show(interaction)

# ============================================================
# 7. SỰ KIỆN
# ============================================================
@bot.event
async def on_ready():
    log.info("Bot online: %s (ID %s) | discord.py %s", bot.user, bot.user.id, discord.__version__)
    log.info("Cookie: %s | Proxy: %s | yt-dlp %s", "bật" if COOKIE_FILE else "tắt", MANUAL_PROXY or "không", yt_dlp.version.__version__)
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.listening, name="/play"))

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    p = players.get(member.guild.id)
    if not p or p._destroyed:
        return
    if member.id == bot.user.id:
        if before.channel and not after.channel:
            await asyncio.sleep(5)  # chờ xem discord.py có tự nối lại không
            vc = member.guild.voice_client
            if p is players.get(member.guild.id) and not (vc and vc.is_connected()):
                await p.notify("⚠️ Bot đã bị ngắt khỏi phòng voice.")
                await p.destroy(disconnect=False)
        return
    if member.bot or not p.vc or not p.vc.channel:
        return
    humans = [m for m in p.vc.channel.members if not m.bot]
    p.on_humans_changed(len(humans))

@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        msg = f"⏳ Chậm lại chút, thử lại sau {error.retry_after:.1f}s."
    else:
        log.error("Lỗi lệnh /%s: %s", interaction.command.name if interaction.command else "?", traceback.format_exc())
        msg = f"❌ Có lỗi xảy ra: `{trunc(clean_err(error), 200)}`"
    try:
        await reply(interaction, msg, ephemeral=True)
    except Exception:
        pass

# ============================================================
# 8. LỆNH SLASH
# ============================================================
@tree.command(name="play", description="Tìm bài (hiện menu chọn) hoặc phát link / playlist")
@app_commands.describe(
    query="Tên bài hát hoặc URL (YouTube, SoundCloud, Bandcamp, mp3, playlist...)",
    source="Nền tảng khi tìm theo tên",
    top="Chèn bài lên đầu hàng chờ",
    first="Phát luôn kết quả đầu tiên, không hiện menu",
)
@app_commands.choices(
    source=[
        app_commands.Choice(name="Tự động (YouTube + SoundCloud)", value="auto"),
        app_commands.Choice(name="YouTube", value="youtube"),
        app_commands.Choice(name="SoundCloud", value="soundcloud"),
    ]
)
@app_commands.checks.cooldown(1, 3.0)
async def play_cmd(
    interaction: discord.Interaction,
    query: str,
    source: str = "auto",
    top: bool = False,
    first: bool = False,
):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await reply(interaction, "❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await reply(interaction, "❌ Bạn phải vào một phòng voice trước.", ephemeral=True)

    await interaction.response.defer()
    q = query.strip()
    name, uid = interaction.user.display_name, interaction.user.id

    try:
        if q.startswith(("http://", "https://")):
            tracks, title = await load_url(q, name, uid)
            result = await do_enqueue(interaction, tracks, top=top, playlist_title=title)
            if isinstance(result, str):
                return await reply(interaction, result)
            return await reply(interaction, embed=result)

        results, note = await search_tracks(q, source, name, uid)
        if not results:
            return await reply(interaction, note)
        if first:
            result = await do_enqueue(interaction, [results[0]], top=top)
            if isinstance(result, str):
                return await reply(interaction, result)
            return await reply(interaction, embed=result)

        view = SearchView(uid, results, top)
        msg = await reply(interaction, embed=search_embed(q, results, note), view=view)
        view.message = msg
    except Exception as e:
        log.warning("/play lỗi: %s", traceback.format_exc())
        await reply(interaction, f"❌ Không xử lý được yêu cầu: {friendly_error(e)}")

@tree.command(name="skip", description="Bỏ qua bài đang phát")
async def skip_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    if not p.current:
        return await reply(interaction, "❌ Không có bài nào đang phát.", ephemeral=True)
    title = p.current.title
    p.skip()
    await reply(interaction, f"⏭️ Đã bỏ qua **{esc(title)}**.")

@tree.command(name="skipto", description="Nhảy tới bài số N trong hàng chờ")
@app_commands.describe(index="Số thứ tự trong /queue")
async def skipto_cmd(interaction: discord.Interaction, index: int):
    p = await guard(interaction)
    if not p:
        return
    if index < 1 or index > len(p.queue):
        return await reply(interaction, "❌ Số thứ tự không hợp lệ.", ephemeral=True)
    del p.queue[: index - 1]
    p.skip()
    await reply(interaction, f"⏭️ Đã nhảy tới bài **#{index}**.")

@tree.command(name="pause", description="Tạm dừng nhạc")
async def pause_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    if not p.is_playing():
        return await reply(interaction, "❌ Không có bài nào đang phát.", ephemeral=True)
    p.pause()
    await p.refresh_panel()
    await reply(interaction, "⏸️ Đã tạm dừng.")

@tree.command(name="resume", description="Phát tiếp nhạc")
async def resume_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    if not p.is_paused():
        return await reply(interaction, "❌ Nhạc không ở trạng thái tạm dừng.", ephemeral=True)
    p.resume()
    await p.refresh_panel()
    await reply(interaction, "▶️ Đã phát tiếp.")

@tree.command(name="stop", description="Dừng nhạc, xóa hàng chờ và rời phòng")
async def stop_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    await reply(interaction, "⏹️ Đã dừng nhạc và rời phòng voice.")
    await p.destroy()

@tree.command(name="nowplaying", description="Xem bài đang phát")
async def nowplaying_cmd(interaction: discord.Interaction):
    p = await guard(interaction, same_channel=False)
    if not p:
        return
    if not p.current:
        return await reply(interaction, "🔇 Hiện không phát bài nào.", ephemeral=True)
    await reply(interaction, embed=p.now_embed(), view=ControlView(p.guild.id))

@tree.command(name="queue", description="Xem hàng chờ")
async def queue_cmd(interaction: discord.Interaction):
    p = await guard(interaction, same_channel=False)
    if not p:
        return
    e, page = queue_embed(p, 0)
    await reply(interaction, embed=e, view=QueueView(p.guild.id, page))

@tree.command(name="loop", description="Đổi chế độ lặp")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Tắt", value="off"),
        app_commands.Choice(name="Lặp 1 bài", value="track"),
        app_commands.Choice(name="Lặp cả hàng chờ", value="queue"),
    ]
)
async def loop_cmd(interaction: discord.Interaction, mode: str):
    p = await guard(interaction)
    if not p:
        return
    p.loop_mode = mode
    await p.refresh_panel()
    await reply(interaction, f"🔁 Chế độ lặp: **{LOOP_LABELS[mode]}**")

@tree.command(name="shuffle", description="Trộn ngẫu nhiên hàng chờ")
async def shuffle_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    if len(p.queue) < 2:
        return await reply(interaction, "❌ Cần ít nhất 2 bài trong hàng chờ.", ephemeral=True)
    random.shuffle(p.queue)
    await reply(interaction, f"🔀 Đã trộn **{len(p.queue)}** bài.")

@tree.command(name="remove", description="Xóa một bài khỏi hàng chờ")
@app_commands.describe(index="Số thứ tự trong /queue")
async def remove_cmd(interaction: discord.Interaction, index: int):
    p = await guard(interaction)
    if not p:
        return
    if index < 1 or index > len(p.queue):
        return await reply(interaction, "❌ Số thứ tự không hợp lệ.", ephemeral=True)
    removed = p.queue.pop(index - 1)
    await reply(interaction, f"🗑️ Đã xóa **{esc(removed.title)}**.")

@tree.command(name="clear", description="Xóa toàn bộ hàng chờ (giữ bài đang phát)")
async def clear_cmd(interaction: discord.Interaction):
    p = await guard(interaction)
    if not p:
        return
    n = len(p.queue)
    p.queue.clear()
    await reply(interaction, f"🧹 Đã xóa **{n}** bài khỏi hàng chờ.")

@tree.command(name="volume", description="Chỉnh âm lượng (1-150)")
@app_commands.describe(value="Âm lượng 1-150 (mặc định 70)")
async def volume_cmd(interaction: discord.Interaction, value: app_commands.Range[int, 1, 150]):
    p = await guard(interaction)
    if not p:
        return
    p.set_volume(value)
    await p.refresh_panel()
    await reply(interaction, f"🔊 Âm lượng: **{p.volume}%**")

@tree.command(name="seek", description="Tua tới thời điểm (vd: 90 hoặc 1:30)")
@app_commands.describe(time="Số giây hoặc mm:ss")
async def seek_cmd(interaction: discord.Interaction, time: str):
    p = await guard(interaction)
    if not p:
        return
    secs = parse_time(time)
    if secs is None or secs < 0:
        return await reply(interaction, "❌ Định dạng sai. Dùng `90` hoặc `1:30`.", ephemeral=True)
    if not p.current or not p.current.duration:
        return await reply(interaction, "❌ Không thể tua bài này (live hoặc không có bài).", ephemeral=True)
    if secs >= p.current.duration:
        return await reply(interaction, f"❌ Bài chỉ dài {fmt_time(p.current.duration)}.", ephemeral=True)
    p.seek(secs)
    await reply(interaction, f"⏩ Đã tua tới **{fmt_time(secs)}**.")

@tree.command(name="join", description="Cho bot vào phòng voice của bạn")
async def join_cmd(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await reply(interaction, "❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await reply(interaction, "❌ Bạn cần vào phòng voice trước.", ephemeral=True)
    await interaction.response.defer()
    ch = interaction.user.voice.channel
    p = players.get(interaction.guild.id)
    created = False
    if not p or p._destroyed:
        p = GuildPlayer(bot, interaction.guild)
        players[interaction.guild.id] = p
        created = True
    p.text_channel = interaction.channel
    err = await p.connect(ch)
    if err:
        if created:
            await p.destroy()
        return await reply(interaction, err)
    p.ensure_task()
    await reply(interaction, f"✅ Đã vào {ch.mention}.")

@tree.command(name="stay247", description="Bật/tắt treo bot 24/7 trong phòng voice")
async def stay_cmd(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await reply(interaction, "❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await reply(interaction, "❌ Bạn cần vào phòng voice trước.", ephemeral=True)
    await interaction.response.defer()
    ch = interaction.user.voice.channel
    p = players.get(interaction.guild.id)
    created = False
    if not p or p._destroyed:
        p = GuildPlayer(bot, interaction.guild)
        players[interaction.guild.id] = p
        created = True
    p.text_channel = interaction.channel
    err = await p.connect(ch)
    if err:
        if created:
            await p.destroy()
        return await reply(interaction, err)
    p.stay_247 = not p.stay_247
    p.ensure_task()
    if p.stay_247 and p._alone_task:
        p._alone_task.cancel()
    await p.refresh_panel()
    await reply(interaction, f"📌 Chế độ 24/7 tại {ch.mention}: **{'BẬT' if p.stay_247 else 'TẮT'}**")

@tree.command(name="stats", description="Thông tin hoạt động của bot")
async def stats_cmd(interaction: discord.Interaction):
    up = int(time.time() - START_TIME)
    d, rem = divmod(up, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    active = [p for p in players.values() if p.is_playing()]
    e = discord.Embed(color=COLOR_MAIN, title="📊 Trạng thái bot")
    e.add_field(name="Uptime", value=f"{d}d {h}h {m}m {s}s")
    e.add_field(name="Ping", value=f"{bot.latency * 1000:.0f} ms")
    e.add_field(name="Server", value=str(len(bot.guilds)))
    e.add_field(name="Player", value=f"{len(players)} (đang phát: {len(active)})")
    mem = rss_mb()
    e.add_field(name="RAM", value=f"{mem:.0f} MB" if mem else "?")
    e.add_field(name="Cookie", value="Có" if COOKIE_FILE else "Không")
    e.set_footer(text=f"discord.py {discord.__version__} • yt-dlp {yt_dlp.version.__version__}")
    await reply(interaction, embed=e)

@tree.command(name="help", description="Danh sách lệnh")
async def help_cmd(interaction: discord.Interaction):
    e = discord.Embed(color=COLOR_MAIN, title="🎧 Lệnh bot nhạc")
    e.description = (
        "**/play** `<tên hoặc link>` — hiện menu chọn bài (chọn nhiều bài được), hỗ trợ playlist\n"
        "`first:True` phát luôn kết quả đầu • `top:True` chèn lên đầu hàng chờ\n"
        "**/skip /skipto /pause /resume /stop**\n"
        "**/queue /nowplaying /remove /clear /shuffle /loop**\n"
        "**/volume /seek** `1:30`\n"
        "**/join /stay247** — vào phòng / treo 24/7\n"
        "**/stats** — trạng thái bot"
    )
    await reply(interaction, embed=e, ephemeral=True)

# ============================================================
# 9. WEB SERVER GIỮ UPTIME (Render)
# ============================================================
flask_app = Flask(__name__)

@flask_app.route("/")
@flask_app.route("/health")
def health():
    return jsonify(
        status="ok",
        uptime=int(time.time() - START_TIME),
        guilds=len(bot.guilds),
        players=len(players),
    ), 200

def keep_alive() -> None:
    port = int(os.environ.get("PORT", 8080))
    Thread(
        target=lambda: flask_app.run(host="0.0.0.0", port=port, use_reloader=False),
        daemon=True,
    ).start()

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Thiếu biến môi trường DISCORD_TOKEN!")
    keep_alive()
    bot.run(token, log_handler=None)
