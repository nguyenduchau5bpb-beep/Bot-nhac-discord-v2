# Bot Nhạc Discord (`Bot-nhac-discord-v2`)

Bot nhạc Discord viết bằng Python (`discord.py`, `yt-dlp`, `static-ffmpeg`) kèm Flask endpoint giữ trạng thái hoạt động trên nền tảng cloud.

## Các lệnh Slash hỗ trợ
- `/play <query>`: Tìm kiếm hoặc phát nhạc từ link YouTube.
- `/skip`: Bỏ qua bài hiện tại.
- `/pause`: Tạm dừng hoặc phát tiếp.
- `/nowplaying`: Xem bài đang phát và thời lượng.
- `/queue`: Xem hàng chờ hiện tại.
- `/remove <index>`: Xóa bài theo số thứ tự trong hàng chờ.
- `/clear`: Xóa toàn bộ bài chờ phía sau.
- `/stop`: Dừng nhạc, xóa hàng chờ và rời voice channel.

## Biến môi trường
- `DISCORD_TOKEN` *(bắt buộc)*: Token của Discord Bot.
- `PORT` *(tùy chọn, mặc định `8080`)*: Cổng cho web server Flask.
- `YTDL_COOKIES_B64` *(tùy chọn)*: Chuỗi Base64 của file cookie định dạng Netscape (`cookies.txt`) để hỗ trợ xác thực YouTube.
- `YTDL_COOKIES_FILE` *(tùy chọn)*: Đường dẫn tới file `cookies.txt` nếu có sẵn trên hệ thống.
- `YTDL_PROXY` *(tùy chọn)*: Địa chỉ proxy nếu cần định tuyến lưu lượng `yt-dlp`.
