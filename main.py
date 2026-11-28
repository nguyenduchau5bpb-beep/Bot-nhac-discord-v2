import os
import re
import time
import base64
import random
import tempfile
import traceback
import asyncio
import socket
from urllib.request import Request, urlopen
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from flask import Flask
from threading import Thread
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp
import static_ffmpeg

# --- 0. CÀI FFMPEG TỰ ĐỘNG ---
static_ffmpeg.add_paths()

# --- 1. WEB SERVER FLASK GIỮ UPTIME ---
flask_app = Flask(__name__)

@flask_app.route("/")
@flask_app.route("/health")
def health():
    return "Bot nhạc Discord 24/7 đang hoạt động!", 200

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False)

def keep_alive():
    Thread(target=run_flask, daemon=True).start()

# --- 2. PROXY SOURCES, AUTO FETCH & AUTO CHECK ---
PROXY_SOURCES = [
    "https://raw.githubusercontent.com/Monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/zaeem20/FREE_PROXY_LIST/master/http.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/proxy.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY_List/master/http.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
]

HOST_PORT_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})\b")

class ProxyManager:
    def __init__(self, sources: list[str], ttl_seconds: int = 900, max_working: int = 30):
        self.sources = sources
        self.ttl_seconds = ttl_seconds
        self.max_working = max_working
        self.working_proxies: list[str] = []
        self.bad_proxies: set[str] = set()
        self.last_checked_at: float = 0.0
        self.last_summary: str = "Chưa kiểm tra proxy."
        self._lock = asyncio.Lock()

    @staticmethod
    def _normalize_proxy(raw_line: str) -> str | None:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            return None
        match = HOST_PORT_RE.search(line)
        if not match:
            return None
        ip, port_str = match.group(1), match.group(2)
        port = int(port_str)
        if not (1 <= port <= 65535):
            return None
        octets = [int(x) for x in ip.split(".")]
        if any(o < 0 or o > 255 for o in octets):
            return None
        # Bỏ qua dải IP private/loopback
        if octets[0] in (0, 10, 127) or (octets[0] == 192 and octets[1] == 168) or (octets[0] == 172 and 16 <= octets[1] <= 31):
            return None
        return f"http://{ip}:{port}"

    def _fetch_all_raw_proxies(self) -> tuple[list[str], list[str]]:
        collected: set[str] = set()
        source_logs: list[str] = []
        for url in self.sources:
            try:
                req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urlopen(req, timeout=10) as resp:
                    text = resp.read().decode("utf-8", errors="ignore")
                before_cnt = len(collected)
                for line in text.splitlines():
                    norm = self._normalize_proxy(line)
                    if norm:
                        collected.add(norm)
                added = len(collected) - before_cnt
                source_logs.append(f"{url.split('/')[3]}: +{added}")
            except Exception as e:
                source_logs.append(f"{url.split('/')[3]}: lỗi ({e.__class__.__name__})")
        return list(collected), source_logs

    @staticmethod
    def _check_single_proxy(proxy_url: str, timeout: float = 3.5) -> tuple[str | None, float]:
        """Kiểm tra TCP socket tới proxy và thử gửi request HTTP nhẹ."""
        try:
            without_scheme = proxy_url.replace("http://", "", 1)
            host, port_s = without_scheme.rsplit(":", 1)
            port = int(port_s)
            start = time.monotonic()

            with socket.create_connection((host, port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                req_bytes = b"HEAD http://www.gstatic.com/generate_204 HTTP/1.1\r\nHost: www.gstatic.com\r\nConnection: close\r\n\r\n"
                sock.sendall(req_bytes)
                data = sock.recv(128)
                if not data or b"HTTP/" not in data:
                    return None, 999.0
                latency = time.monotonic() - start
                return proxy_url, latency
        except Exception:
            return None, 999.0

    def _refresh_sync(self, force: bool = False) -> str:
        now = time.monotonic()
        if not force and self.working_proxies and (now - self.last_checked_at) < self.ttl_seconds:
            return self.last_summary

        candidates, src_logs = self._fetch_all_raw_proxies()
        # Lọc các proxy đã đánh dấu lỗi lần trước (trừ khi hết sạch thì reset)
        filtered = [p for p in candidates if p not in self.bad_proxies]
        if not filtered:
            self.bad_proxies.clear()
            filtered = candidates

        random.shuffle(filtered)
        # Giới hạn số lượng test mỗi lượt để không tốn quá nhiều thời gian trên host
        sample = filtered[:350]
        alive_with_latency: list[tuple[str, float]] = []

        if sample:
            with ThreadPoolExecutor(max_workers=35) as pool:
                futures = [pool.submit(self._check_single_proxy, p, 3.0) for p in sample]
                for fut in as_completed(futures):
                    ok_proxy, lat = fut.result()
                    if ok_proxy:
                        alive_with_latency.append((ok_proxy, lat))

        alive_with_latency.sort(key=lambda item: item[1])
        self.working_proxies = [p for p, _ in alive_with_latency[: self.max_working]]
        self.last_checked_at = time.monotonic()
        self.last_summary = (
            f"Tổng ứng viên: {len(candidates)} | Đã test: {len(sample)} | "
            f"Sống: {len(self.working_proxies)} | Nguồn: {', '.join(src_logs)}"
        )
        print(f"[ProxyManager] {self.last_summary}")
        return self.last_summary

    async def refresh(self, force: bool = False) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._refresh_sync, force)

    async def get_proxies(self, limit: int = 6, force_refresh: bool = False) -> list[str]:
        if force_refresh or not self.working_proxies or (time.monotonic() - self.last_checked_at) >= self.ttl_seconds:
            await self.refresh(force=force_refresh)
        async with self._lock:
            alive = [p for p in self.working_proxies if p not in self.bad_proxies]
            if not alive:
                alive = list(self.working_proxies)
            return alive[:limit]

    async def mark_bad(self, proxy_url: str):
        async with self._lock:
            self.bad_proxies.add(proxy_url)
            if proxy_url in self.working_proxies:
                self.working_proxies.remove(proxy_url)

proxy_manager = ProxyManager(PROXY_SOURCES)

# --- 3. CẤU HÌNH COOKIE / PROXY CHỐNG CHẶN IP ---
def setup_cookie_file() -> str | None:
    env_path = os.environ.get("YTDL_COOKIES_FILE", "").strip()
    if env_path:
        if os.path.exists(env_path):
            return env_path
        print(f"⚠️ YTDL_COOKIES_FILE trỏ tới đường dẫn không tồn tại: {env_path}")

    b64_raw = os.environ.get("YTDL_COOKIES_B64", "").strip()
    if b64_raw:
        cleaned_b64 = re.sub(r"\s+", "", b64_raw)
        try:
            decoded = base64.b64decode(cleaned_b64, validate=True)
            tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False)
            tmp.write(decoded)
            tmp.close()
            return tmp.name
        except Exception as e:
            print(f"❌ Không thể giải mã YTDL_COOKIES_B64: {e}")

    return None

COOKIE_FILE = setup_cookie_file()
MANUAL_PROXY = os.environ.get("YTDL_PROXY", "").strip() or None

def build_ytdl_options(
    extract_stream: bool = True,
    loose_format: bool = False,
    proxy_url: str | None = None,
) -> dict:
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",
        "socket_timeout": 12,
        "retries": 2,
        "fragment_retries": 2,
        "skip_download": extract_stream,
        "extractor_args": {
            "youtube": {
                "player_client": ["web", "mweb"],
            }
        },
    }
    if not loose_format:
        opts["format"] = "bestaudio/best"
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    if proxy_url:
        opts["proxy"] = proxy_url
    return opts

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
        "-analyzeduration 0 -probesize 32k"
    ),
    "options": "-vn",
}

# --- 4. CẤU TRÚC DỮ LIỆU & TRẠNG THÁI ---
@dataclass
class Track:
    title: str
    webpage_url: str
    query: str
    duration: int | None
    requester: str
    stream_url: str | None = None
    proxy_used: str | None = None

@dataclass
class GuildPlayerState:
    queue: list[Track]
    current: Track | None = None
    started_at: float | None = None
    paused_at: float | None = None
    total_paused: float = 0.0
    channel: discord.abc.Messageable | None = None
    lock: asyncio.Lock = None

    def __post_init__(self):
        if self.lock is None:
            self.lock = asyncio.Lock()

    def elapsed_seconds(self) -> int:
        if self.started_at is None:
            return 0
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        return max(0, int(now - self.started_at - self.total_paused))

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

player_states: dict[int, GuildPlayerState] = {}

def get_state(guild_id: int) -> GuildPlayerState:
    if guild_id not in player_states:
        player_states[guild_id] = GuildPlayerState(queue=[])
    return player_states[guild_id]

def format_duration(seconds: int | None) -> str:
    if not seconds or seconds < 0:
        return "Không rõ"
    mins, secs = divmod(int(seconds), 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"

def format_error_detail(exc: BaseException, max_len: int = 850) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    if len(msg) > max_len:
        msg = msg[:max_len] + "... (xem đầy đủ trong log)"
    return msg

def classify_ytdl_error(err_text: str) -> str:
    lower = err_text.lower()
    if any(k in lower for k in ["requested format is not available", "format is not available"]):
        return "🎞️ **Không có định dạng video/audio phù hợp cho yêu cầu hiện tại.**"
    if any(k in lower for k in ["sign in to confirm", "bot", "429", "too many requests", "blocked", "captcha", "ip"]):
        return "🚫 **YouTube yêu cầu xác thực bot / chặn IP.** Đã thử xoay proxy tự động; nếu vẫn lỗi hãy cập nhật `YTDL_COOKIES_B64`."
    if any(k in lower for k in ["timed out", "connection", "network", "unreachable", "name or service not known", "proxy"]):
        return "🌐 **Lỗi kết nối mạng hoặc proxy phản hồi chậm/chết.**"
    if any(k in lower for k in ["private video", "unavailable", "age-restricted", "members-only"]):
        return "🔒 **Video riêng tư, giới hạn độ tuổi hoặc bị khóa theo vùng IP.**"
    return "⚠️ **Lỗi trích xuất dữ liệu từ yt-dlp.**"

async def send_notice(guild_id: int, message: str):
    state = get_state(guild_id)
    if state.channel:
        try:
            await state.channel.send(message)
        except Exception:
            pass

# --- 5. SỰ KIỆN BOT & XỬ LÝ LỖI TOÀN CỤC ---
@bot.event
async def on_ready():
    print(f"🤖 Bot online: {bot.user} (ID: {bot.user.id})")
    print(f"🍪 Cookie: {'Đang bật (' + COOKIE_FILE + ')' if COOKIE_FILE else 'Chưa cấu hình'}")
    print(f"🌐 Manual Proxy: {MANUAL_PROXY if MANUAL_PROXY else 'Không dùng (dùng auto-check proxy)'}")
    # Khởi tạo pool proxy ngầm khi khởi động
    asyncio.create_task(proxy_manager.refresh(force=True))
    try:
        synced = await bot.tree.sync()
        print(f"✅ Đã đồng bộ {len(synced)} lệnh Slash!")
    except Exception as e:
        print(f"❌ Lỗi đồng bộ lệnh Slash: {e}")

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if not member.guild or member.bot:
        return
    vc = member.guild.voice_client
    if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel:
        non_bots = [m for m in vc.channel.members if not m.bot]
        if len(non_bots) == 0:
            state = get_state(member.guild.id)
            async with state.lock:
                state.queue.clear()
                state.current = None
            try:
                await vc.disconnect()
                await send_notice(member.guild.id, "👋 Không còn ai trong phòng voice, bot đã tự rời và dọn hàng chờ.")
            except Exception as e:
                print(f"[auto leave error guild={member.guild.id}] {e}")

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    detail = format_error_detail(error)
    cmd_name = interaction.command.name if interaction.command else "unknown"
    print(f"[Slash Error /{cmd_name}] {traceback.format_exc()}")
    text = f"❌ **Lỗi thực thi lệnh `/{cmd_name}`:** `{detail}`"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except Exception:
        pass

# --- 6. TÌM KIẾM, XOAY PROXY, LẤY STREAM & KẾT NỐI VOICE ---
def _extract_stream_url(info: dict) -> str | None:
    if info.get("url"):
        return info["url"]
    formats = info.get("formats") or []
    audio_only = [f for f in formats if f.get("acodec") != "none" and f.get("vcodec") == "none" and f.get("url")]
    if audio_only:
        return audio_only[-1]["url"]
    any_audio = [f for f in formats if f.get("acodec") != "none" and f.get("url")]
    if any_audio:
        return any_audio[-1]["url"]
    return None

def _ytdl_extract_sync(target: str, need_stream: bool, proxy_url: str | None) -> dict:
    try:
        with yt_dlp.YoutubeDL(build_ytdl_options(extract_stream=need_stream, loose_format=False, proxy_url=proxy_url)) as ytdl:
            return ytdl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as e:
        if "requested format is not available" in str(e).lower():
            with yt_dlp.YoutubeDL(build_ytdl_options(extract_stream=need_stream, loose_format=True, proxy_url=proxy_url)) as ytdl:
                return ytdl.extract_info(target, download=False)
        raise

async def resolve_track(query_or_url: str, requester: str, need_stream: bool = False) -> tuple[Track | None, str | None]:
    cleaned = query_or_url.strip()
    is_url = cleaned.startswith(("http://", "https://"))
    target = cleaned if is_url else f"ytsearch:{cleaned}"

    # Danh sách lần thử: nếu có MANUAL_PROXY thì dùng trước; nếu không thì thử trực tiếp rồi fallback sang proxy tự check
    attempts: list[tuple[str, str | None]] = []
    if MANUAL_PROXY:
        attempts.append((f"Manual Proxy ({MANUAL_PROXY})", MANUAL_PROXY))
    else:
        attempts.append(("Kết nối trực tiếp", None))
        checked_proxies = await proxy_manager.get_proxies(limit=5)
        for p in checked_proxies:
            attempts.append((f"Auto Proxy ({p})", p))

    errors_log: list[str] = []

    for label, p_url in attempts:
        def _run(current_proxy=p_url):
            info = _ytdl_extract_sync(target, need_stream=need_stream, proxy_url=current_proxy)
            if not info:
                return None, "yt-dlp trả về dữ liệu rỗng (`None`)."
            if "entries" in info:
                entries = [e for e in info["entries"] if e]
                if not entries:
                    return None, f"Không tìm thấy kết quả nào cho `{cleaned}`."
                entry = entries[0]
            else:
                entry = info

            webpage_url = entry.get("webpage_url") or (cleaned if is_url else "")
            stream_url = _extract_stream_url(entry) if need_stream else None
            return Track(
                title=entry.get("title") or "Unknown",
                webpage_url=webpage_url,
                query=webpage_url or cleaned,
                duration=entry.get("duration"),
                requester=requester,
                stream_url=stream_url,
                proxy_used=current_proxy,
            ), None

        try:
            track, inner_err = await asyncio.to_thread(_run)
            if track and (not need_stream or track.stream_url):
                return track, None
            errors_log.append(f"• **{label}:** {inner_err or 'Không lấy được stream URL.'}")
        except yt_dlp.utils.DownloadError as e:
            raw = format_error_detail(e, max_len=350)
            errors_log.append(f"• **{label}:** `{raw}`")
            if p_url and p_url != MANUAL_PROXY:
                await proxy_manager.mark_bad(p_url)
        except Exception as e:
            raw = format_error_detail(e, max_len=350)
            print(f"[resolve_track error via {label}] {traceback.format_exc()}")
            errors_log.append(f"• **{label}:** `{raw}`")
            if p_url and p_url != MANUAL_PROXY:
                await proxy_manager.mark_bad(p_url)

    combined = "\n".join(errors_log[-5:])
    hint = classify_ytdl_error(combined)
    return None, f"{hint}\n**Chi tiết các lần thử:**\n{combined}"

async def ensure_voice(interaction: discord.Interaction, voice_channel: discord.VoiceChannel) -> tuple[discord.VoiceClient | None, str | None]:
    guild = interaction.guild
    if not guild:
        return None, "❌ Không tìm thấy thông tin server."

    vc = guild.voice_client
    last_err = ""

    for attempt in range(1, 3):
        try:
            if vc is None:
                vc = await voice_channel.connect(timeout=25.0, reconnect=True)
                return vc, None
            if not isinstance(vc, discord.VoiceClient):
                return None, f"❌ Voice client hiện tại không hỗ trợ phát nhạc (`{type(vc).__name__}`)."
            if not vc.is_connected():
                await vc.disconnect(force=True)
                vc = await voice_channel.connect(timeout=25.0, reconnect=True)
                return vc, None
            if vc.channel != voice_channel:
                await vc.move_to(voice_channel)
            return vc, None
        except asyncio.TimeoutError as e:
            last_err = f"Timeout khi kết nối voice (lần {attempt}/2): {format_error_detail(e)}"
        except discord.ClientException as e:
            last_err = f"Lỗi Discord Client (lần {attempt}/2): {format_error_detail(e)}"
        except Exception as e:
            last_err = f"Lỗi kết nối voice (lần {attempt}/2): {format_error_detail(e)}"
            print(f"[ensure_voice error] {traceback.format_exc()}")

        await asyncio.sleep(1.5)
        vc = guild.voice_client

    return None, (
        f"❌ **Không thể vào phòng voice `{voice_channel.name}`.**\n"
        f"**Chi tiết:** `{last_err}`\n"
        f"*Kiểm tra:* Quyền **Connect / Speak** của bot, `PyNaCl` / `davey`, và trạng thái voice của server."
    )

def _after_play(error: BaseException | None, guild_id: int, voice_client: discord.VoiceClient):
    if error:
        detail = format_error_detail(error)
        print(f"[after_play error guild={guild_id}] {detail}")
        asyncio.run_coroutine_threadsafe(
            send_notice(guild_id, f"⚠️ **Lỗi trong lúc phát nhạc:** `{detail}`"),
            bot.loop,
        )

    fut = asyncio.run_coroutine_threadsafe(
        play_next_in_queue(guild_id, voice_client),
        bot.loop,
    )
    try:
        fut.result(timeout=25)
    except Exception as e:
        print(f"[play_next_in_queue future error guild={guild_id}] {traceback.format_exc()}")

async def play_next_in_queue(guild_id: int, voice_client: discord.VoiceClient) -> Track | None:
    state = get_state(guild_id)
    async with state.lock:
        if not voice_client or not voice_client.is_connected():
            state.queue.clear()
            state.current = None
            state.started_at = None
            state.paused_at = None
            state.total_paused = 0.0
            return None

        while state.queue:
            track = state.queue.pop(0)
            resolved, err = await resolve_track(track.query, track.requester, need_stream=True)
            if err or not resolved or not resolved.stream_url:
                reason = err or "Không lấy được stream URL."
                await send_notice(
                    guild_id,
                    f"⚠️ **Bỏ qua `{track.title}` vì lỗi lấy stream:**\n{reason}",
                )
                continue

            track.title = resolved.title or track.title
            track.webpage_url = resolved.webpage_url or track.webpage_url
            track.duration = resolved.duration if resolved.duration is not None else track.duration
            track.stream_url = resolved.stream_url
            track.proxy_used = resolved.proxy_used

            try:
                ffmpeg_opts = dict(FFMPEG_OPTIONS)
                if track.proxy_used:
                    ffmpeg_opts["before_options"] = f'-http_proxy {track.proxy_used} ' + ffmpeg_opts["before_options"]
                source = discord.FFmpegPCMAudio(track.stream_url, **ffmpeg_opts)
                state.current = track
                state.started_at = time.monotonic()
                state.paused_at = None
                state.total_paused = 0.0
                voice_client.play(
                    source,
                    after=lambda err: _after_play(err, guild_id, voice_client),
                )
                return track
            except Exception as e:
                detail = format_error_detail(e)
                print(f"[FFmpeg play error guild={guild_id}] {traceback.format_exc()}")
                await send_notice(
                    guild_id,
                    f"⚠️ **Không thể khởi tạo FFmpeg cho `{track.title}`**, chuyển bài tiếp theo...\n**Chi tiết:** `{detail}`",
                )

        state.current = None
        state.started_at = None
        state.paused_at = None
        state.total_paused = 0.0
        try:
            await voice_client.disconnect()
        except Exception as e:
            print(f"[disconnect error guild={guild_id}] {e}")
        return None

# --- 7. SLASH COMMANDS ---
@bot.tree.command(name="play", description="Tìm và phát nhạc từ YouTube / URL")
@app_commands.describe(query="Tên bài hát hoặc link YouTube")
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()

    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await interaction.followup.send("❌ Lệnh này chỉ dùng trong server.")

    if not interaction.user.voice or not interaction.user.voice.channel:
        return await interaction.followup.send("❌ Bạn cần vào một phòng voice trước khi dùng `/play`.")

    state = get_state(interaction.guild_id)
    if interaction.channel:
        state.channel = interaction.channel

    voice_client, vc_err = await ensure_voice(interaction, interaction.user.voice.channel)
    if vc_err or not voice_client:
        return await interaction.followup.send(vc_err or "❌ Không thể kết nối voice.")

    track, err = await resolve_track(query, interaction.user.display_name, need_stream=False)
    if err or not track:
        return await interaction.followup.send(err or "❌ Không tìm thấy bài hát.")

    is_busy = voice_client.is_playing() or voice_client.is_paused()
    async with state.lock:
        state.queue.append(track)
        pos = len(state.queue)

    if is_busy:
        dur_text = format_duration(track.duration)
        await interaction.followup.send(
            f"✅ Đã thêm vào hàng chờ **#{pos}**: **{track.title}** (`{dur_text}`) — yêu cầu bởi *{track.requester}*"
        )
    else:
        started = await play_next_in_queue(interaction.guild_id, voice_client)
        if started and voice_client.is_playing():
            dur_text = format_duration(started.duration)
            via_text = f" | Proxy: `{started.proxy_used}`" if started.proxy_used else ""
            await interaction.followup.send(
                f"🎶 Đang phát: **{started.title}** (`{dur_text}`) — yêu cầu bởi *{started.requester}*{via_text}"
            )
        else:
            await interaction.followup.send(
                f"⚠️ Đã nhận **{track.title}** nhưng chưa bắt đầu phát được. Hãy kiểm tra thông báo lỗi ở trên hoặc xem log server."
            )

@bot.tree.command(name="proxycheck", description="Tải lại và kiểm tra danh sách proxy từ 5 nguồn")
async def proxycheck_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    summary = await proxy_manager.refresh(force=True)
    sample_list = ", ".join(f"`{p}`" for p in proxy_manager.working_proxies[:8]) or "*Không có proxy sống*"
    await interaction.followup.send(
        f"🔄 **Kết quả kiểm tra proxy:**\n{summary}\n**Top proxy sống:** {sample_list}",
        ephemeral=True,
    )

@bot.tree.command(name="skip", description="Bỏ qua bài hát hiện tại")
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client if interaction.guild else None
    if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
        current_title = get_state(interaction.guild_id).current.title if interaction.guild_id and get_state(interaction.guild_id).current else "bài hiện tại"
        vc.stop()
        await interaction.response.send_message(f"⏭️ Đã bỏ qua **{current_title}**.")
    else:
        await interaction.response.send_message("❌ Hiện không có bài hát nào đang phát hoặc tạm dừng.", ephemeral=True)

@bot.tree.command(name="pause", description="Tạm dừng hoặc phát tiếp nhạc")
async def pause_cmd(interaction: discord.Interaction):
    vc = interaction.guild.voice_client if interaction.guild else None
    if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
        return await interaction.response.send_message("❌ Bot hiện không ở trong phòng voice nào.", ephemeral=True)

    state = get_state(interaction.guild_id)
    if vc.is_playing():
        vc.pause()
        state.paused_at = time.monotonic()
        await interaction.response.send_message("⏸️ Đã tạm dừng nhạc.")
    elif vc.is_paused():
        vc.resume()
        if state.paused_at is not None:
            state.total_paused += time.monotonic() - state.paused_at
            state.paused_at = None
        await interaction.response.send_message("▶️ Đã phát tiếp nhạc.")
    else:
        await interaction.response.send_message("❌ Không có bài hát nào để tạm dừng/phát tiếp.", ephemeral=True)

@bot.tree.command(name="nowplaying", description="Xem thông tin bài hát đang phát")
async def nowplaying_cmd(interaction: discord.Interaction):
    if not interaction.guild_id:
        return await interaction.response.send_message("❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    state = get_state(interaction.guild_id)
    vc = interaction.guild.voice_client if interaction.guild else None
    if not state.current or not isinstance(vc, discord.VoiceClient) or not (vc.is_playing() or vc.is_paused()):
        return await interaction.response.send_message("🔇 Hiện không có bài hát nào đang phát.", ephemeral=True)

    status = "⏸️ Tạm dừng" if vc.is_paused() else "▶️ Đang phát"
    elapsed = format_duration(state.elapsed_seconds())
    total = format_duration(state.current.duration)
    proxy_info = f"\n🌐 Proxy: `{state.current.proxy_used}`" if state.current.proxy_used else ""
    await interaction.response.send_message(
        f"{status}: **{state.current.title}**\n"
        f"⏱️ Thời gian: `{elapsed} / {total}` | 👤 Yêu cầu: *{state.current.requester}*{proxy_info}"
    )

@bot.tree.command(name="queue", description="Xem danh sách bài hát trong hàng chờ")
async def queue_cmd(interaction: discord.Interaction):
    if not interaction.guild_id:
        return await interaction.response.send_message("❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    state = get_state(interaction.guild_id)
    lines = []
    if state.current:
        lines.append(f"🎶 **Đang phát:** {state.current.title} (`{format_duration(state.current.duration)}`)")

    if not state.queue:
        if not lines:
            return await interaction.response.send_message("📭 Hàng chờ hiện đang trống.", ephemeral=True)
        lines.append("\n*Hàng chờ tiếp theo đang trống.*")
        return await interaction.response.send_message("\n".join(lines))

    lines.append("\n📜 **Tiếp theo:**")
    for idx, item in enumerate(state.queue[:15], start=1):
        lines.append(f"**{idx}.** {item.title} (`{format_duration(item.duration)}`) — *{item.requester}*")
    if len(state.queue) > 15:
        lines.append(f"*...và {len(state.queue) - 15} bài khác.*")

    await interaction.response.send_message("\n".join(lines))

@bot.tree.command(name="remove", description="Xóa một bài khỏi hàng chờ theo số thứ tự")
@app_commands.describe(index="Số thứ tự bài trong /queue (bắt đầu từ 1)")
async def remove_cmd(interaction: discord.Interaction, index: int):
    if not interaction.guild_id:
        return await interaction.response.send_message("❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    state = get_state(interaction.guild_id)
    async with state.lock:
        if index < 1 or index > len(state.queue):
            return await interaction.response.send_message("❌ Số thứ tự không hợp lệ. Hãy kiểm tra lại bằng `/queue`.", ephemeral=True)
        removed = state.queue.pop(index - 1)
    await interaction.response.send_message(f"🗑️ Đã xóa khỏi hàng chờ: **{removed.title}**")

@bot.tree.command(name="clear", description="Xóa toàn bộ bài hát đang chờ (giữ bài hiện tại)")
async def clear_cmd(interaction: discord.Interaction):
    if not interaction.guild_id:
        return await interaction.response.send_message("❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    state = get_state(interaction.guild_id)
    async with state.lock:
        count = len(state.queue)
        state.queue.clear()
    await interaction.response.send_message(f"🧹 Đã xóa **{count}** bài khỏi hàng chờ.")

@bot.tree.command(name="stop", description="Dừng phát nhạc, xóa hàng chờ và rời phòng")
async def stop_cmd(interaction: discord.Interaction):
    if interaction.guild_id is not None:
        state = get_state(interaction.guild_id)
        async with state.lock:
            state.queue.clear()
            state.current = None
            state.started_at = None
            state.paused_at = None
            state.total_paused = 0.0

    vc = interaction.guild.voice_client if interaction.guild else None
    try:
        if vc and vc.is_connected():
            await vc.disconnect()
        await interaction.response.send_message("⏹️ Đã dừng phát nhạc, dọn hàng chờ và rời phòng.")
    except Exception as e:
        await interaction.response.send_message(f"⚠️ Đã dọn hàng chờ nhưng ngắt voice gặp lỗi: `{format_error_detail(e)}`")

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("❌ Thiếu biến môi trường DISCORD_TOKEN! Hãy thiết lập trên host/Render.")
    keep_alive()
    bot.run(token)
