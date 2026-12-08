# tele-backup

Tự động quét file **mới** hoặc **vừa sửa** trong máy (Desktop, Documents, Downloads…) và gửi lên
Telegram, vào chat riêng giữa bạn và bot của bạn. Lỡ hỏng ổ, mất máy hay xoá nhầm thì file vẫn còn trên Telegram.

- Không cần cài thư viện: chỉ cần **Python 3.8+**
- Lần đầu chỉ **ghi nhận** file đang có (không gửi ồ ạt), từ đó về sau mới gửi file mới
- Đợi file ghi xong mới gửi (không gửi file đang tải dở); bỏ qua file tạm, `node_modules`, `.git`…
- **Chống trùng** bằng SHA-256: đổi tên, copy hay di chuyển file thì không gửi lại
- File > 50 MB (giới hạn của bot) được **tự cắt thành nhiều phần**, ghép lại bằng `join_parts.py`
- Caption ghi rõ đường dẫn, dung lượng, tên máy, giờ sửa, kèm hashtag theo đuôi file (`#pdf`, `#docx`…) để tìm nhanh
- Mất mạng hoặc bị Telegram giới hạn tốc độ thì tự thử lại; không bao giờ chạy trùng 2 bản
- Chạy ngầm khi bật máy: Windows (Startup) và Ubuntu (systemd)

## Cài đặt (~5 phút)

### 1. Tạo bot Telegram
1. Trên Telegram, mở **@BotFather** → gửi `/newbot` → đặt tên → nhận **token** (dạng `123456789:AAH...`).
2. Mở chat với bot vừa tạo và bấm **Start**. Bot chỉ nhắn được cho bạn sau khi bạn bấm Start.

### 2. Cấu hình
```bash
# Windows (cmd, trong thư mục repo)
copy config.example.ini config.ini
# Ubuntu
cp config.example.ini config.ini
```
Mở `config.ini`, dán token vào `bot_token`, sửa `watch_dirs` theo ý. Sau đó:

```bash
python backup.py --get-chat-id   # in ra chat_id → dán vào config.ini
python backup.py --test          # bot nhắn "kết nối OK" là xong
python backup.py                 # chạy (Ctrl+C để dừng)
```
> Trên Windows nếu gõ `python` không được thì dùng `py` thay thế.

### 3. Cho chạy ngầm mỗi khi bật máy

**Windows:** nhấp đúp `install_autostart_windows.bat`. Script sẽ gửi tin thử, tạo shortcut trong Startup rồi chạy ngầm luôn (không hiện cửa sổ).
Muốn tắt hẳn thì chạy `uninstall_autostart_windows.bat`.

**Ubuntu:**
```bash
mkdir -p ~/.config/systemd/user
cp tele-backup.service ~/.config/systemd/user/   # sửa ExecStart nếu repo không nằm ở ~/tele-backup
systemctl --user daemon-reload
systemctl --user enable --now tele-backup
journalctl --user -u tele-backup -f              # xem log trực tiếp
```

## Các lệnh

| Lệnh | Tác dụng |
|---|---|
| `python backup.py` | Chạy liên tục, quét mỗi `scan_interval` giây |
| `python backup.py --once` | Quét 1 lần rồi thoát |
| `python backup.py --status` | Xem đã gửi bao nhiêu file, 10 file gần nhất |
| `python backup.py --test` | Gửi tin nhắn thử |
| `python backup.py --get-chat-id` | Lấy chat_id |
| `python backup.py --upload-existing` | Với thư mục chưa quét lần nào: gửi luôn cả file đang có |
| `python join_parts.py <thư mục>` | Ghép file bị cắt nhiều phần |

## Lấy lại file bị cắt nhiều phần
File > 49 MB được gửi thành `ten_file.part001of004`, `ten_file.part002of004`… Tải **đủ** các phần về cùng 1 thư mục rồi chạy:
```bash
python join_parts.py "C:\Users\<bạn>\Downloads\Telegram Desktop"
```
Script in ra 16 ký tự sha256; trùng với dòng 🔑 trong caption tức là file nguyên vẹn.

## Cách hoạt động
1. Cứ `scan_interval` giây lại duyệt các thư mục trong `watch_dirs`, so kích thước và thời gian sửa với `state.db`.
2. File mới hoặc vừa đổi phải đứng yên ít nhất `settle_seconds` giây và không đổi giữa 2 lần quét thì mới được xử lý.
3. Tính SHA-256: nội dung đã từng gửi thì bỏ qua, chưa có thì gửi bằng `sendDocument` (cắt thành nhiều phần nếu cần) rồi lưu lại.
4. Gửi lỗi do mất mạng thì để lần quét sau thử lại. Telegram từ chối 5 lần liên tiếp thì bỏ file đó và nhắn báo cho bạn.

## Lưu ý
- **Giữ bí mật `bot_token`**: ai có token là lấy được file trong chat với bot. `config.ini` đã nằm trong `.gitignore`; đừng đưa nó lên GitHub public.
- Chat với bot lưu trên cloud của Telegram và **không mã hoá đầu-cuối**. Đừng cho thư mục chứa mật khẩu hay giấy tờ quá nhạy cảm vào `watch_dirs`; nếu cần thì nén có mật khẩu trước.
- Bot chỉ gửi được file ≤ 50 MB mỗi lần nên tool tự cắt file lớn. Muốn gửi nguyên file tới 2 GB thì phải tự chạy [Local Bot API server](https://github.com/tdlib/telegram-bot-api) và đổi `api_base`.
- Windows 11 có bật OneDrive thì Desktop/Documents thật ra nằm ở `C:\Users\<bạn>\OneDrive\...`. Tool tự dò ra, nhưng ghi thẳng đường dẫn đầy đủ cũng được.
- Ubuntu cài tiếng Pháp thì thư mục là `~/Bureau`, `~/Téléchargements`.
- Log nằm ở `tele-backup.log`, trạng thái ở `state.db`. Xoá `state.db` thì tool coi như chạy lần đầu.
- Đặt repo ở đâu cũng được, kể cả trong thư mục đang theo dõi, vì tool tự bỏ qua thư mục của chính nó.

## Cấu trúc
```
backup.py                       chương trình chính
join_parts.py                   ghép file bị cắt
config.example.ini              mẫu cấu hình → copy thành config.ini
install_autostart_windows.bat   chạy ngầm cùng Windows
uninstall_autostart_windows.bat gỡ chạy ngầm
tele-backup.service             service systemd cho Ubuntu
```
