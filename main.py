import os
import re
import time
import base64
import tempfile
import traceback
import asyncio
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

# --- 2. CẤU HÌNH COOKIE / PROXY CHỐNG CHẶN IP ---
def setup_cookie_file() -> str | None:
    """Nạp cookie từ YTDL_COOKIES_FILE hoặc YTDL_COOKIES_B64 ra file tạm."""
    env_path = os.environ.get("YTDL_COOKIES_FILE", "").strip()
    if env_path:
        if os.path.exists(env_path):
            return env_path
        print(f"⚠️ YTDL_COOKIES_FILE trỏ tới đường dẫn không tồn tại: {env_path}")

    b64_raw = os.environ.get("YTDL_COOKIES_B64", "").strip()
    if b64_raw:
        # Loại bỏ khoảng trắng/xuống dòng vô tình dính khi copy trên điện thoại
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
PROXY_URL = os.environ.get("YTDL_PROXY", "").strip() or None

def build_ytdl_options(extract_stream: bool = True) -> dict:
    opts = {
        "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "default_search": "ytsearch",
        "source_address": "0.0.0.0",
        "socket_timeout": 15,
        "retries": 3,
        "fragment_retries": 3,
        "skip_download": extract_stream,
        "extractor_args": {
            "youtube": {
                "player_client": ["android", "web"],
            }
        },
    }
    if COOKIE_FILE:
        opts["cookiefile"] = COOKIE_FILE
    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    return opts

FFMPEG_OPTIONS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
        "-analyzeduration 0 -probesize 32k"
    ),
    "options": "-vn",
}

# --- 3. CẤU TRÚC DỮ LIỆU & TRẠNG THÁI ---
@dataclass
class Track:
    title: str
    webpage_url: str
    query: str
    duration: int | None
    requester: str
    stream_url: str | None = None

@dataclass
class GuildPlayerState:
    queue: list[Track]
    current: Track | None = None
    started_at: float | None = None
    paused_at: float | None = None
    total_paused: float = 0.0
    channel: discord.abc.Messageable | None = None
    lock: asyncio.Lock = None  # khởi tạo trong __post_init__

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
    if any(k in lower for k in ["sign in to confirm", "bot", "429", "too many requests", "blocked", "captcha", "ip"]):
        return "🚫 **YouTube yêu cầu xác thực bot / chặn IP.** Hãy cập nhật `YTDL_COOKIES_B64` (cookie mới) hoặc cấu hình `YTDL_PROXY`."
    if any(k in lower for k in ["timed out", "connection", "network", "unreachable", "name or service not known"]):
        return "🌐 **Lỗi kết nối mạng khi gọi YouTube.** Kiểm tra mạng của host hoặc thử lại."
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

# --- 4. SỰ KIỆN BOT & XỬ LÝ LỖI TOÀN CỤC ---
@bot.event
async def on_ready():
    print(f"🤖 Bot online: {bot.user} (ID: {bot.user.id})")
    print(f"🍪 Cookie: {'Đang bật (' + COOKIE_FILE + ')' if COOKIE_FILE else 'Chưa cấu hình'}")
    print(f"🌐 Proxy: {PROXY_URL if PROXY_URL else 'Không dùng'}")
    try:
        synced = await bot.tree.sync()
        print(f"✅ Đã đồng bộ {len(synced)} lệnh Slash!")
    except Exception as e:
        print(f"❌ Lỗi đồng bộ lệnh Slash: {e}")

@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    # Tự rời phòng nếu chỉ còn mình bot trong voice channel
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

# --- 5. TÌM KIẾM, LẤY STREAM & KẾT NỐI VOICE ---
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

async def resolve_track(query_or_url: str, requester: str, need_stream: bool = False) -> tuple[Track | None, str | None]:
    """Tìm metadata hoặc lấy trực tiếp stream URL từ YouTube/URL."""
    def _run():
        cleaned = query_or_url.strip()
        is_url = cleaned.startswith(("http://", "https://"))
        target = cleaned if is_url else f"ytsearch:{cleaned}"
        opts = build_ytdl_options(extract_stream=need_stream)
        with yt_dlp.YoutubeDL(opts) as ytdl:
            info = ytdl.extract_info(target, download=False)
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
            ), None

    try:
        return await asyncio.to_thread(_run)
    except yt_dlp.utils.DownloadError as e:
        raw = format_error_detail(e)
        hint = classify_ytdl_error(raw)
        return None, f"{hint}\n**Chi tiết:** `{raw}`"
    except Exception as e:
        raw = format_error_detail(e)
        print(f"[resolve_track error] {traceback.format_exc()}")
        return None, f"❌ **Lỗi không mong muốn khi xử lý nguồn nhạc:** `{raw}`"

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
        fut.result(timeout=20)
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
            # Luôn lấy stream mới ngay lúc phát để tránh hết hạn URL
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

            try:
                source = discord.FFmpegPCMAudio(track.stream_url, **FFMPEG_OPTIONS)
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

        # Hàng chờ trống
        state.current = None
        state.started_at = None
        state.paused_at = None
        state.total_paused = 0.0
        try:
            await voice_client.disconnect()
        except Exception as e:
            print(f"[disconnect error guild={guild_id}] {e}")
        return None

# --- 6. SLASH COMMANDS ---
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
            await interaction.followup.send(
                f"🎶 Đang phát: **{started.title}** (`{dur_text}`) — yêu cầu bởi *{started.requester}*"
            )
        else:
            await interaction.followup.send(
                f"⚠️ Đã nhận **{track.title}** nhưng chưa bắt đầu phát được. Hãy kiểm tra thông báo lỗi ở trên hoặc xem log server."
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
    await interaction.response.send_message(
        f"{status}: **{state.current.title}**\n"
        f"⏱️ Thời gian: `{elapsed} / {total}` | 👤 Yêu cầu: *{state.current.requester}*"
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
 
