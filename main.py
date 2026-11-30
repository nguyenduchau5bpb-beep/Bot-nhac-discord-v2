import os
import re
import time
import base64
import random
import tempfile
import traceback
import asyncio
from dataclasses import dataclass, field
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
    return "Bot nhạc Discord đa kênh & đa nền tảng đang hoạt động!", 200

def run_flask():
    port = int(os.environ.get("PORT", 8080))
    flask_app.run(host="0.0.0.0", port=port, use_reloader=False)

def keep_alive():
    Thread(target=run_flask, daemon=True).start()

# --- 2. CẤU HÌNH COOKIE / PROXY CHO YT-DLP ---
def setup_cookie_file() -> str | None:
    env_path = os.environ.get("YTDL_COOKIES_FILE", "").strip()
    if env_path:
        if os.path.exists(env_path):
            return env_path
        print(f"⚠️ YTDL_COOKIES_FILE không tồn tại: {env_path}")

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
            print(f"❌ Lỗi giải mã YTDL_COOKIES_B64: {e}")

    return None

COOKIE_FILE = setup_cookie_file()
MANUAL_PROXY = os.environ.get("YTDL_PROXY", "").strip() or None

def clamp_discord_text(text: str, limit: int = 1850) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 26].rstrip() + "\n... (đã rút gọn cho Discord)"

def format_duration(seconds: int | None) -> str:
    if not seconds or seconds < 0:
        return "Live / Không rõ"
    mins, secs = divmod(int(seconds), 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"

def format_error_detail(exc: BaseException, max_len: int = 240) -> str:
    msg = str(exc).strip() or exc.__class__.__name__
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = re.sub(r"\s+", " ", msg)
    if len(msg) > max_len:
        msg = msg[:max_len] + "..."
    return msg

def build_ytdl_options(
    extract_stream: bool = True,
    loose_format: bool = False,
    use_youtube_clients: bool = True,
) -> dict:
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "source_address": "0.0.0.0",
        "socket_timeout": 12,
        "retries": 2,
        "fragment_retries": 2,
        "skip_download": extract_stream,
    }
    if not loose_format:
        opts["format"] = "bestaudio/best/best"
    if use_youtube_clients:
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["web_safari", "web"],
            }
        }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    if MANUAL_PROXY:
        opts["proxy"] = MANUAL_PROXY
    return opts

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
        "-analyzeduration 0 -probesize 32k"
    ),
    "options": "-vn",
}

# --- 3. VOICE CLIENT ĐỘC LẬP CHO TỪNG KÊNH TRONG 1 SERVER ---
class MultiChannelVoiceClient(discord.VoiceClient):
    """
    Cho phép bot kết nối và phát nhạc đồng thời ở nhiều kênh voice trong cùng một Guild
    bằng cách không ghi đè vào một slot guild.voice_client duy nhất.
    """
    pass

# --- 4. CẤU TRÚC BÀI HÁT & PHÒNG PHÁT NHẠC ---
@dataclass
class Track:
    title: str
    webpage_url: str
    query: str
    platform: str
    duration: int | None
    requester: str
    stream_url: str | None = None

@dataclass
class RoomPlayer:
    guild_id: int
    channel_id: int
    channel_name: str
    voice_client: MultiChannelVoiceClient | None = None
    queue: list[Track] = field(default_factory=list)
    current: Track | None = None
    loop_mode: str = "off"  # off | track | queue
    stay_247: bool = False
    started_at: float | None = None
    paused_at: float | None = None
    total_paused: float = 0.0
    text_channel: discord.abc.Messageable | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def elapsed_seconds(self) -> int:
        if self.started_at is None:
            return 0
        now = self.paused_at if self.paused_at is not None else time.monotonic()
        return max(0, int(now - self.started_at - self.total_paused))

    def is_playing(self) -> bool:
        return bool(self.voice_client and self.voice_client.is_connected() and self.voice_client.is_playing())

    def is_paused(self) -> bool:
        return bool(self.voice_client and self.voice_client.is_connected() and self.voice_client.is_paused())

    def is_busy(self) -> bool:
        return self.is_playing() or self.is_paused()

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

# Key: (guild_id, voice_channel_id)
rooms: dict[tuple[int, int], RoomPlayer] = {}

def get_room(guild_id: int, voice_channel: discord.VoiceChannel | discord.StageChannel) -> RoomPlayer:
    key = (guild_id, voice_channel.id)
    if key not in rooms:
        rooms[key] = RoomPlayer(
            guild_id=guild_id,
            channel_id=voice_channel.id,
            channel_name=voice_channel.name,
        )
    else:
        rooms[key].channel_name = voice_channel.name
    return rooms[key]

def get_guild_rooms(guild_id: int) -> list[RoomPlayer]:
    return [r for (gid, _), r in rooms.items() if gid == guild_id]

async def notify_room(room: RoomPlayer, content: str):
    if room.text_channel:
        try:
            await room.text_channel.send(clamp_discord_text(content))
        except Exception:
            pass

async def safe_reply(interaction: discord.Interaction, content: str, view: discord.ui.View | None = None, ephemeral: bool = False):
    text = clamp_discord_text(content)
    kwargs = {"ephemeral": ephemeral}
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(text, **kwargs)
    else:
        await interaction.response.send_message(text, **kwargs)

# --- 5. TRÍCH XUẤT & TÌM KIẾM ĐA NỀN TẢNG ---
def detect_platform_name(extractor: str | None, url: str) -> str:
    ext = (extractor or "").lower()
    u = url.lower()
    if "youtube" in ext or "youtu.be" in u or "youtube.com" in u:
        return "YouTube"
    if "soundcloud" in ext or "soundcloud.com" in u:
        return "SoundCloud"
    if "bandcamp" in ext or "bandcamp.com" in u:
        return "Bandcamp"
    if "mixcloud" in ext or "mixcloud.com" in u:
        return "Mixcloud"
    if "twitch" in ext or "twitch.tv" in u:
        return "Twitch"
    if "vimeo" in ext or "vimeo.com" in u:
        return "Vimeo"
    if "generic" in ext:
        return "Direct Audio"
    return extractor or "Web Media"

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

def _extract_once_sync(target: str, need_stream: bool, is_youtube: bool) -> dict:
    try:
        with yt_dlp.YoutubeDL(
            build_ytdl_options(
                extract_stream=need_stream,
                loose_format=False,
                use_youtube_clients=is_youtube,
            )
        ) as ytdl:
            return ytdl.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as e:
        if "requested format is not available" in str(e).lower():
            with yt_dlp.YoutubeDL(
                build_ytdl_options(
                    extract_stream=need_stream,
                    loose_format=True,
                    use_youtube_clients=is_youtube,
                )
            ) as ytdl:
                return ytdl.extract_info(target, download=False)
        raise

async def resolve_multiplatform_track(
    query_or_url: str,
    requester: str,
    source_mode: str = "auto",
    need_stream: bool = False,
) -> tuple[Track | None, str | None]:
    """
    source_mode:
    - 'auto': Nếu là URL thì chạy trực tiếp URL; nếu là từ khóa thì thử ytsearch -> scsearch.
    - 'youtube': Chỉ tìm trên YouTube (ytsearch).
    - 'soundcloud': Chỉ tìm trên SoundCloud (scsearch).
    """
    cleaned = query_or_url.strip()
    is_url = cleaned.startswith(("http://", "https://"))

    if is_url:
        candidates = [("URL trực tiếp", cleaned, ("youtube.com" in cleaned.lower() or "youtu.be" in cleaned.lower()))]
    elif source_mode == "soundcloud":
        candidates = [("SoundCloud", f"scsearch1:{cleaned}", False)]
    elif source_mode == "youtube":
        candidates = [("YouTube", f"ytsearch1:{cleaned}", True)]
    else:
        candidates = [
            ("YouTube", f"ytsearch1:{cleaned}", True),
            ("SoundCloud", f"scsearch1:{cleaned}", False),
        ]

    errors: list[str] = []

    for label, target, is_yt in candidates:
        def _run(t=target, yt_flag=is_yt):
            info = _extract_once_sync(t, need_stream=need_stream, is_youtube=yt_flag)
            if not info:
                return None, "Không nhận được dữ liệu từ nguồn."
            if "entries" in info:
                entries = [e for e in info["entries"] if e]
                if not entries:
                    return None, f"Không có kết quả cho `{cleaned}`."
                entry = entries[0]
            else:
                entry = info

            webpage_url = entry.get("webpage_url") or (cleaned if is_url else "")
            platform = detect_platform_name(entry.get("extractor_key") or entry.get("extractor"), webpage_url or target)
            stream_url = _extract_stream_url(entry) if need_stream else None

            return Track(
                title=entry.get("title") or "Unknown",
                webpage_url=webpage_url,
                query=webpage_url or target,
                platform=platform,
                duration=entry.get("duration"),
                requester=requester,
                stream_url=stream_url,
            ), None

        try:
            track, inner_err = await asyncio.to_thread(_run)
            if track and (not need_stream or track.stream_url):
                return track, None
            errors.append(f"• **{label}:** {inner_err or 'Không lấy được stream URL.'}")
        except yt_dlp.utils.DownloadError as e:
            raw = format_error_detail(e, max_len=190)
            print(f"[DownloadError {label}] {e}")
            errors.append(f"• **{label}:** `{raw}`")
        except Exception as e:
            raw = format_error_detail(e, max_len=190)
            print(f"[resolve_multiplatform_track {label}] {traceback.format_exc()}")
            errors.append(f"• **{label}:** `{raw}`")

    joined = "\n".join(errors)
    return None, clamp_discord_text(f"❌ **Không tìm/phát được bài hát trên các nguồn đã thử:**\n{joined}")

# --- 6. QUẢN LÝ KẾT NỐI VOICE ĐỘC LẬP TỪNG KÊNH ---
async def ensure_room_voice(room: RoomPlayer, voice_channel: discord.VoiceChannel | discord.StageChannel) -> tuple[MultiChannelVoiceClient | None, str | None]:
    vc = room.voice_client
    last_err = ""

    for attempt in range(1, 3):
        try:
            if vc is not None and vc.is_connected():
                if vc.channel and vc.channel.id != voice_channel.id:
                    await vc.move_to(voice_channel)
                return vc, None

            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass

            vc = await voice_channel.connect(
                timeout=25.0,
                reconnect=True,
                cls=MultiChannelVoiceClient,
            )
            room.voice_client = vc
            return vc, None
        except asyncio.TimeoutError as e:
            last_err = f"Hết thời gian chờ kết nối voice (lần {attempt}/2): {format_error_detail(e, 140)}"
        except discord.ClientException as e:
            last_err = f"Lỗi Discord Voice Client (lần {attempt}/2): {format_error_detail(e, 140)}"
        except Exception as e:
            last_err = f"Lỗi kết nối voice (lần {attempt}/2): {format_error_detail(e, 140)}"
            print(f"[ensure_room_voice error] {traceback.format_exc()}")

        await asyncio.sleep(1.5)

    return None, clamp_discord_text(
        f"❌ **Không thể vào phòng `{voice_channel.name}`.**\n"
        f"**Chi tiết:** `{last_err}`\n"
        f"*Gợi ý:* Kiểm tra quyền **Connect / Speak** của bot ở phòng voice này."
    )

def _after_room_play(error: BaseException | None, guild_id: int, channel_id: int):
    room = rooms.get((guild_id, channel_id))
    if not room:
        return

    if error:
        detail = format_error_detail(error, 200)
        print(f"[after_room_play error guild={guild_id} ch={channel_id}] {error}")
        asyncio.run_coroutine_threadsafe(
            notify_room(room, f"⚠️ **Lỗi phát nhạc tại `{room.channel_name}`:** `{detail}`"),
            bot.loop,
        )

    fut = asyncio.run_coroutine_threadsafe(
        advance_room_queue(room),
        bot.loop,
    )
    try:
        fut.result(timeout=25)
    except Exception as e:
        print(f"[advance_room_queue future error] {traceback.format_exc()}")

async def advance_room_queue(room: RoomPlayer) -> Track | None:
    async with room.lock:
        vc = room.voice_client
        if not vc or not vc.is_connected():
            room.queue.clear()
            room.current = None
            room.started_at = None
            room.paused_at = None
            room.total_paused = 0.0
            return None

        # Xử lý chế độ lặp trước khi lấy bài tiếp theo
        if room.current is not None:
            if room.loop_mode == "track":
                room.queue.insert(0, room.current)
            elif room.loop_mode == "queue":
                room.queue.append(room.current)

        while room.queue:
            next_track = room.queue.pop(0)
            source_hint = "soundcloud" if next_track.platform == "SoundCloud" and not next_track.query.startswith("http") else "auto"
            resolved, err = await resolve_multiplatform_track(
                next_track.query,
                next_track.requester,
                source_mode=source_hint,
                need_stream=True,
            )
            if err or not resolved or not resolved.stream_url:
                await notify_room(
                    room,
                    f"⚠️ **Bỏ qua `{next_track.title}`** tại phòng `{room.channel_name}`:\n{err or 'Không lấy được stream.'}",
                )
                continue

            next_track.title = resolved.title or next_track.title
            next_track.webpage_url = resolved.webpage_url or next_track.webpage_url
            next_track.platform = resolved.platform or next_track.platform
            next_track.duration = resolved.duration if resolved.duration is not None else next_track.duration
            next_track.stream_url = resolved.stream_url

            try:
                audio_source = discord.FFmpegPCMAudio(next_track.stream_url, **FFMPEG_OPTIONS)
                room.current = next_track
                room.started_at = time.monotonic()
                room.paused_at = None
                room.total_paused = 0.0
                vc.play(
                    audio_source,
                    after=lambda err, gid=room.guild_id, cid=room.channel_id: _after_room_play(err, gid, cid),
                )
                return next_track
            except Exception as e:
                detail = format_error_detail(e, 180)
                print(f"[FFmpeg error room={room.channel_id}] {traceback.format_exc()}")
                await notify_room(
                    room,
                    f"⚠️ **Lỗi FFmpeg cho `{next_track.title}`** tại `{room.channel_name}`, đang chuyển bài kế tiếp: `{detail}`",
                )

        # Hết nhạc
        room.current = None
        room.started_at = None
        room.paused_at = None
        room.total_paused = 0.0

        if not room.stay_247:
            try:
                await vc.disconnect()
            except Exception as e:
                print(f"[disconnect room error] {e}")
            room.voice_client = None
        return None

# --- 7. BẢNG NÚT ĐIỀU KHIỂN NHANH CHO TỪNG PHÒNG ---
class RoomControlView(discord.ui.View):
    def __init__(self, guild_id: int, channel_id: int):
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.channel_id = channel_id

    def _get_target_room(self, interaction: discord.Interaction) -> tuple[RoomPlayer | None, str | None]:
        room = rooms.get((self.guild_id, self.channel_id))
        if not room or not room.voice_client or not room.voice_client.is_connected():
            return None, "❌ Phòng phát nhạc này hiện không còn hoạt động."
        if isinstance(interaction.user, discord.Member):
            if not interaction.user.voice or not interaction.user.voice.channel or interaction.user.voice.channel.id != self.channel_id:
                return None, f"❌ Bạn cần ở trong phòng voice **{room.channel_name}** để bấm nút điều khiển phòng này."
        return room, None

    @discord.ui.button(label="⏯️ Tạm dừng / Tiếp", style=discord.ButtonStyle.secondary)
    async def btn_pause(self, interaction: discord.Interaction, button: discord.ui.Button):
        room, err = self._get_target_room(interaction)
        if err or not room or not room.voice_client:
            return await interaction.response.send_message(err or "❌ Lỗi phòng.", ephemeral=True)
        vc = room.voice_client
        if vc.is_playing():
            vc.pause()
            room.paused_at = time.monotonic()
            await interaction.response.send_message(f"⏸️ Đã tạm dừng nhạc ở **{room.channel_name}**.")
        elif vc.is_paused():
            vc.resume()
            if room.paused_at is not None:
                room.total_paused += time.monotonic() - room.paused_at
                room.paused_at = None
            await interaction.response.send_message(f"▶️ Đã phát tiếp nhạc ở **{room.channel_name}**.")
        else:
            await interaction.response.send_message("❌ Không có bài nào đang phát.", ephemeral=True)

    @discord.ui.button(label="⏭️ Bỏ qua", style=discord.ButtonStyle.primary)
    async def btn_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        room, err = self._get_target_room(interaction)
        if err or not room or not room.voice_client:
            return await interaction.response.send_message(err or "❌ Lỗi phòng.", ephemeral=True)
        if room.is_busy():
            title = room.current.title if room.current else "bài hiện tại"
            room.voice_client.stop()
            await interaction.response.send_message(f"⏭️ Đã bỏ qua **{title}** ở **{room.channel_name}**.")
        else:
            await interaction.response.send_message("❌ Không có bài nào để bỏ qua.", ephemeral=True)

    @discord.ui.button(label="🔁 Lặp", style=discord.ButtonStyle.secondary)
    async def btn_loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        room, err = self._get_target_room(interaction)
        if err or not room:
            return await interaction.response.send_message(err or "❌ Lỗi phòng.", ephemeral=True)
        order = ["off", "track", "queue"]
        labels = {"off": "Tắt lặp", "track": "Lặp 1 bài", "queue": "Lặp cả hàng chờ"}
        room.loop_mode = order[(order.index(room.loop_mode) + 1) % len(order)]
        await interaction.response.send_message(f"🔁 Chế độ lặp tại **{room.channel_name}**: **{labels[room.loop_mode]}**")

    @discord.ui.button(label="📜 Hàng chờ", style=discord.ButtonStyle.secondary)
    async def btn_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        room = rooms.get((self.guild_id, self.channel_id))
        if not room:
            return await interaction.response.send_message("📭 Phòng này chưa có hàng chờ.", ephemeral=True)
        lines = [f"🎧 **Phòng:** `{room.channel_name}` | 🔁 Lặp: `{room.loop_mode}` | 📌 Treo 24/7: `{'Bật' if room.stay_247 else 'Tắt'}`"]
        if room.current:
            lines.append(f"🎶 **Đang phát:** [{room.current.platform}] {room.current.title} (`{format_duration(room.current.duration)}`)")
        if room.queue:
            lines.append("\n**Tiếp theo:**")
            for idx, item in enumerate(room.queue[:10], start=1):
                lines.append(f"**{idx}.** [{item.platform}] {item.title} (`{format_duration(item.duration)}`)")
            if len(room.queue) > 10:
                lines.append(f"*...và {len(room.queue) - 10} bài khác.*")
        else:
            lines.append("\n*Hàng chờ tiếp theo đang trống.*")
        await interaction.response.send_message(clamp_discord_text("\n".join(lines)), ephemeral=True)

    @discord.ui.button(label="⏹️ Dừng", style=discord.ButtonStyle.danger)
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        room, err = self._get_target_room(interaction)
        if err or not room:
            return await interaction.response.send_message(err or "❌ Lỗi phòng.", ephemeral=True)
        async with room.lock:
            room.queue.clear()
            room.current = None
            room.loop_mode = "off"
            room.stay_247 = False
        if room.voice_client and room.voice_client.is_connected():
            await room.voice_client.disconnect()
        room.voice_client = None
        await interaction.response.send_message(f"⏹️ Đã dừng nhạc và rời phòng **{room.channel_name}**.")

# --- 8. SỰ KIỆN BOT ---
@bot.event
async def on_ready():
    print(f"🤖 Bot online: {bot.user} (ID: {bot.user.id})")
    print(f"🍪 Cookie: {'Đang bật (' + COOKIE_FILE + ')' if COOKIE_FILE else 'Chưa cấu hình'}")
    print(f"🌐 Proxy: {MANUAL_PROXY if MANUAL_PROXY else 'Không dùng'}")
    try:
        synced = await bot.tree.sync()
        print(f"✅ Đã đồng bộ {len(synced)} lệnh Slash!")
    except Exception as e:
        print(f"❌ Lỗi đồng bộ Slash Commands: {e}")

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if not member.guild or member.bot:
        return
    # Kiểm tra các phòng voice trong guild mà bot đang tham gia
    for room in get_guild_rooms(member.guild.id):
        vc = room.voice_client
        if vc and vc.is_connected() and vc.channel and not room.stay_247:
            non_bots = [m for m in vc.channel.members if not m.bot]
            if len(non_bots) == 0:
                async with room.lock:
                    room.queue.clear()
                    room.current = None
                try:
                    await vc.disconnect()
                    room.voice_client = None
                    await notify_room(room, f"👋 Không còn ai trong phòng **{room.channel_name}**, bot đã tự rời.")
                except Exception as e:
                    print(f"[auto leave error room={room.channel_id}] {e}")

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    detail = format_error_detail(error)
    cmd_name = interaction.command.name if interaction.command else "unknown"
    print(f"[Slash Error /{cmd_name}] {traceback.format_exc()}")
    try:
        await safe_reply(interaction, f"❌ **Lỗi lệnh `/{cmd_name}`:** `{detail}`", ephemeral=True)
    except Exception:
        pass

# --- 9. SLASH COMMANDS ---
def resolve_user_room(interaction: discord.Interaction) -> tuple[RoomPlayer | None, str | None]:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return None, "❌ Lệnh này chỉ dùng trong server."
    if not interaction.user.voice or not interaction.user.voice.channel:
        return None, "❌ Bạn cần vào một phòng voice trước."
    room = rooms.get((interaction.guild.id, interaction.user.voice.channel.id))
    if not room or not room.voice_client or not room.voice_client.is_connected():
        return None, f"❌ Bot hiện chưa kết nối vào phòng voice **{interaction.user.voice.channel.name}**."
    return room, None

@bot.tree.command(name="play", description="Tìm & phát nhạc từ YouTube, SoundCloud, Bandcamp hoặc link bất kỳ")
@app_commands.describe(
    query="Tên bài hát hoặc URL (YouTube, SoundCloud, Bandcamp, mp3...)",
    source="Chọn nền tảng ưu tiên khi tìm theo tên bài hát",
)
@app_commands.choices(
    source=[
        app_commands.Choice(name="Tự động (YouTube -> SoundCloud)", value="auto"),
        app_commands.Choice(name="SoundCloud", value="soundcloud"),
        app_commands.Choice(name="YouTube", value="youtube"),
    ]
)
async def play_cmd(interaction: discord.Interaction, query: str, source: str = "auto"):
    await interaction.response.defer()

    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await safe_reply(interaction, "❌ Lệnh này chỉ dùng trong server.")

    if not interaction.user.voice or not interaction.user.voice.channel:
        return await safe_reply(interaction, "❌ Bạn phải vào một phòng voice trước khi dùng `/play`.")

    target_channel = interaction.user.voice.channel
    room = get_room(interaction.guild.id, target_channel)
    if interaction.channel:
        room.text_channel = interaction.channel

    vc, vc_err = await ensure_room_voice(room, target_channel)
    if vc_err or not vc:
        return await safe_reply(interaction, vc_err or "❌ Không thể vào phòng voice.")

    track, search_err = await resolve_multiplatform_track(
        query,
        requester=interaction.user.display_name,
        source_mode=source,
        need_stream=False,
    )
    if search_err or not track:
        return await safe_reply(interaction, search_err or "❌ Không tìm thấy bài hát.")

    is_busy = room.is_busy()
    async with room.lock:
        room.queue.append(track)
        pos = len(room.queue)

    view = RoomControlView(interaction.guild.id, target_channel.id)
    if is_busy:
        await safe_reply(
            interaction,
            f"✅ **[Phòng: {room.channel_name}]** Đã thêm vào hàng chờ **#{pos}**:\n"
            f"🎵 **[{track.platform}] {track.title}** (`{format_duration(track.duration)}`) — *{track.requester}*",
            view=view,
        )
    else:
        started = await advance_room_queue(room)
        if started and room.is_playing():
            await safe_reply(
                interaction,
                f"🎶 **[Phòng: {room.channel_name}]** Đang phát:\n"
                f"🎵 **[{started.platform}] {started.title}** (`{format_duration(started.duration)}`) — *{started.requester}*",
                view=view,
            )
        else:
            await safe_reply(
                interaction,
                f"⚠️ Đã thêm **{track.title}** tại phòng **{room.channel_name}** nhưng chưa phát được. Xem thông báo lỗi ở trên hoặc log.",
            )

@bot.tree.command(name="stay247", description="Bật/tắt chế độ treo bot 24/7 trong phòng voice hiện tại")
async def stay247_cmd(interaction: discord.Interaction):
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return await safe_reply(interaction, "❌ Lệnh này chỉ dùng trong server.", ephemeral=True)
    if not interaction.user.voice or not interaction.user.voice.channel:
        return await safe_reply(interaction, "❌ Bạn cần vào phòng voice muốn treo bot trước.", ephemeral=True)

    target_channel = interaction.user.voice.channel
    room = get_room(interaction.guild.id, target_channel)
    if interaction.channel:
        room.text_channel = interaction.channel

    vc, vc_err = await ensure_room_voice(room, target_channel)
    if vc_err or not vc:
        return await safe_reply(interaction, vc_err or "❌ Không thể vào phòng voice.", ephemeral=True)

    room.stay_247 = not room.stay_247
    status = "BẬT 📌 (bot sẽ ở lại phòng kể cả khi hết nhạc)" if room.stay_247 else "TẮT (tự rời khi hết nhạc hoặc hết người)"
    await safe_reply(interaction, f"🔄 Chế độ treo phòng **{room.channel_name}**: **{status}**")

@bot.tree.command(name="rooms", description="Xem tất cả phòng voice bot đang hoạt động trong server")
async def rooms_cmd(interaction: discord.Interaction):
    if not interaction.guild:
        return await safe_reply(interaction, "❌ Lệnh này chỉ dùng trong server.", ephemeral=True)

    active = [
        r for r in get_guild_rooms(interaction.guild.id)
        if r.voice_client and r.voice_client.is_connected()
    ]
    if not active:
        return await safe_reply(interaction, "📭 Bot hiện không kết nối vào phòng voice nào trong server này.", ephemeral=True)

    lines = [f"🎛️ **Danh sách phòng đang hoạt động ({len(active)} phòng):**"]
    for idx, r in enumerate(active, start=1):
        now_txt = f"[{r.current.platform}] {r.current.title}" if r.current else "Đang rảnh (treo phòng)"
        lines.append(
            f"**{idx}. {r.channel_name}** — {now_txt} | Hàng chờ: `{len(r.queue)}` | Treo 24/7: `{'Bật' if r.stay_247 else 'Tắt'}`"
        )
    await safe_reply(interaction, "\n".join(lines))

@bot.tree.command(name="skip", description="Bỏ qua bài đang phát ở phòng voice của bạn")
async def skip_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room or not room.voice_client:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    if room.is_busy():
        title = room.current.title if room.current else "bài hiện tại"
        room.voice_client.stop()
        await safe_reply(interaction, f"⏭️ **[Phòng: {room.channel_name}]** Đã bỏ qua **{title}**.")
    else:
        await safe_reply(interaction, "❌ Không có bài hát nào đang phát.", ephemeral=True)

@bot.tree.command(name="pause", description="Tạm dừng hoặc phát tiếp nhạc ở phòng voice của bạn")
async def pause_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room or not room.voice_client:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    vc = room.voice_client
    if vc.is_playing():
        vc.pause()
        room.paused_at = time.monotonic()
        await safe_reply(interaction, f"⏸️ **[Phòng: {room.channel_name}]** Đã tạm dừng nhạc.")
    elif vc.is_paused():
        vc.resume()
        if room.paused_at is not None:
            room.total_paused += time.monotonic() - room.paused_at
            room.paused_at = None
        await safe_reply(interaction, f"▶️ **[Phòng: {room.channel_name}]** Đã phát tiếp nhạc.")
    else:
        await safe_reply(interaction, "❌ Không có bài hát nào để tạm dừng/tiếp tục.", ephemeral=True)

@bot.tree.command(name="loop", description="Đổi chế độ lặp (Tắt / 1 bài / Hàng chờ) ở phòng của bạn")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Tắt lặp", value="off"),
        app_commands.Choice(name="Lặp 1 bài", value="track"),
        app_commands.Choice(name="Lặp cả hàng chờ", value="queue"),
    ]
)
async def loop_cmd(interaction: discord.Interaction, mode: str):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    room.loop_mode = mode
    labels = {"off": "Tắt lặp", "track": "Lặp 1 bài", "queue": "Lặp cả hàng chờ"}
    await safe_reply(interaction, f"🔁 **[Phòng: {room.channel_name}]** Chế độ lặp: **{labels[mode]}**")

@bot.tree.command(name="shuffle", description="Trộn ngẫu nhiên hàng chờ ở phòng voice của bạn")
async def shuffle_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    async with room.lock:
        if len(room.queue) < 2:
            return await safe_reply(interaction, "❌ Cần ít nhất 2 bài trong hàng chờ để trộn.", ephemeral=True)
        random.shuffle(room.queue)
    await safe_reply(interaction, f"🔀 **[Phòng: {room.channel_name}]** Đã trộn **{len(room.queue)}** bài trong hàng chờ.")

@bot.tree.command(name="nowplaying", description="Xem bài hát đang phát ở phòng voice của bạn")
async def nowplaying_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    if not room.current or not room.is_busy():
        return await safe_reply(interaction, f"🔇 Phòng **{room.channel_name}** hiện không phát bài nào.", ephemeral=True)
    status = "⏸️ Tạm dừng" if room.is_paused() else "▶️ Đang phát"
    await safe_reply(
        interaction,
        f"{status} tại **{room.channel_name}**:\n"
        f"🎵 **[{room.current.platform}] {room.current.title}**\n"
        f"⏱️ `{format_duration(room.elapsed_seconds())} / {format_duration(room.current.duration)}` | 👤 *{room.current.requester}*",
        view=RoomControlView(room.guild_id, room.channel_id),
    )

@bot.tree.command(name="queue", description="Xem hàng chờ ở phòng voice của bạn")
async def queue_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    lines = [f"🎧 **Phòng:** `{room.channel_name}` | 🔁 Lặp: `{room.loop_mode}` | 📌 Treo 24/7: `{'Bật' if room.stay_247 else 'Tắt'}`"]
    if room.current:
        lines.append(f"🎶 **Đang phát:** [{room.current.platform}] {room.current.title} (`{format_duration(room.current.duration)}`)")
    if not room.queue:
        lines.append("\n*Hàng chờ tiếp theo đang trống.*")
        return await safe_reply(interaction, "\n".join(lines))
    lines.append("\n📜 **Tiếp theo:**")
    for idx, item in enumerate(room.queue[:12], start=1):
        lines.append(f"**{idx}.** [{item.platform}] {item.title} (`{format_duration(item.duration)}`) — *{item.requester}*")
    if len(room.queue) > 12:
        lines.append(f"*...và {len(room.queue) - 12} bài khác.*")
    await safe_reply(interaction, "\n".join(lines))

@bot.tree.command(name="remove", description="Xóa một bài khỏi hàng chờ theo số thứ tự")
@app_commands.describe(index="Số thứ tự bài trong /queue (bắt đầu từ 1)")
async def remove_cmd(interaction: discord.Interaction, index: int):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    async with room.lock:
        if index < 1 or index > len(room.queue):
            return await safe_reply(interaction, "❌ Số thứ tự không hợp lệ.", ephemeral=True)
        removed = room.queue.pop(index - 1)
    await safe_reply(interaction, f"🗑️ **[Phòng: {room.channel_name}]** Đã xóa: **{removed.title}**")

@bot.tree.command(name="clear", description="Xóa toàn bộ bài chờ ở phòng voice của bạn")
async def clear_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    async with room.lock:
        count = len(room.queue)
        room.queue.clear()
    await safe_reply(interaction, f"🧹 **[Phòng: {room.channel_name}]** Đã xóa **{count}** bài khỏi hàng chờ.")

@bot.tree.command(name="stop", description="Dừng nhạc, xóa hàng chờ và rời phòng voice của bạn")
async def stop_cmd(interaction: discord.Interaction):
    room, err = resolve_user_room(interaction)
    if err or not room:
        return await safe_reply(interaction, err or "❌ Không tìm thấy phòng.", ephemeral=True)
    async with room.lock:
        room.queue.clear()
        room.current = None
        room.loop_mode = "off"
        room.stay_247 = False
    if room.voice_client and room.voice_client.is_connected():
        await room.voice_client.disconnect()
    room.voice_client = None
    await safe_reply(interaction, f"⏹️ Đã dừng nhạc và rời phòng **{room.channel_name}**.")

if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("❌ Thiếu biến môi trường DISCORD_TOKEN! Hãy thiết lập trên host/Render.")
    keep_alive()
    bot.run(token)
 
