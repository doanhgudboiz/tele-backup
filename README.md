# tele-backup

Tự động quét file **mới** trong máy, **sắp xếp** chúng vào category do bạn tự tạo (Công việc, Ảnh gia đình,
Ảnh bạn bè…) và **backup** lên Telegram. Mỗi category có một folder trên máy và một topic riêng trên Telegram.
Lỡ hỏng ổ, mất máy hay xoá nhầm thì file vẫn còn trên Telegram.

## Nó làm gì

**File mới tải về (Downloads, Desktop…)**
1. **Kiểm tra file đã có trên máy chưa.** Nếu cùng nội dung đã nằm ở chỗ khác (dù khác tên), bot nhắn
   `♻️ File vừa tải đã có sẵn trên máy` kèm đường dẫn và 3 nút:
   - 📂 **Mở file có sẵn**: mở thư mục trên máy tính và **chọn sẵn đúng file đó**
   - 🗑 **Xoá bản mới tải**: chuyển bản vừa tải vào Thùng rác (khôi phục lại được)
   - ✋ **Giữ cả hai**
2. **Tự xếp theo luật**: nếu tên file khớp luật `auto` của category nào (vd `*.docx` → Công việc) thì chuyển luôn.
3. **Hỏi cho vào đâu**: còn lại thì file được backup ngay vào topic **📥 Cần phân loại**, kèm nút:
   `💼 Công việc` `👨‍👩‍👧 Ảnh gia đình` `🎉 Ảnh bạn bè` … `📌 Để nguyên chỗ cũ` `🚫 Không backup` `📂 Mở trên máy`.
   Ảnh có hình thu nhỏ để bạn nhìn mà chọn. Bấm một nút là:
   - file trên máy được **chuyển vào folder** của category (vd `~/TeleBackup/Ảnh gia đình/`)
   - bản backup được **chuyển sang topic** của category và xoá khỏi "Cần phân loại"

**File bạn tự bỏ vào folder category** → gửi thẳng lên topic đó, không hỏi.

**Thêm thư mục mới** (vừa có folder trên máy vừa có topic trên Telegram), 3 cách:
- Trên Telegram gõ `/new Tên` (muốn có icon thì gõ emoji trước, vd `/new 🏖 Du lịch`)
- Bấm **➕ Thư mục mới** trên file đang chờ phân loại → trả lời tin nhắn của bot bằng tên → file được xếp luôn vào thư mục mới
- Trên máy tạo folder mới trong `TeleBackup` (vd `TeleBackup\Du lịch`) → sau khoảng 1–2 phút tool tự tạo topic và backup file bên trong

Thư mục mới được ghi luôn vào `config.ini`. Gõ `/list` để xem các thư mục đang có, `/help` để xem lệnh.

## 🤖 Tự phân loại (học từ các lần bạn chọn)
Tool học trên máy, không gửi nội dung file đi đâu. Nó dựa vào tên file, đuôi file, loại file, nguồn
(Downloads/Desktop) và các mẫu tên quen thuộc như ảnh chụp màn hình, ảnh điện thoại, hoá đơn…
- Mỗi lần bạn bấm chọn thư mục cho một file, tool ghi nhớ lại. File bạn tự bỏ vào folder category cũng được tính.
- File mới tải về giống những file bạn từng xếp thì tool **tự xếp** luôn. Caption ghi `🤖 Tự xếp vào … (95% chắc)`.
  Tool chỉ tự xếp khi thư mục đó đã được chọn ít nhất 5 lần và tên file có dấu hiệu riêng của thư mục đó.
- Chưa đủ chắc thì vẫn hỏi như cũ, kèm nút **⭐ gợi ý** ở trên cùng.
- Mọi file đã backup đều có nút **🔄 Đổi chỗ**: tool xếp sai thì bấm vào, chọn thư mục khác, file trên máy và
  bản backup cùng được chuyển sang. Tool học luôn từ lần sửa đó.

### 🌐 Phân loại theo nguồn tải
Bạn thường nhìn **file tải từ đâu** là biết nó thuộc về đâu, và tool cũng làm y như vậy:
- **Moodle** → 📚 Học tập (thư mục tên kiểu "Học tập", "Cours", "INSA": chọn 1 lần là đủ). Tool nhớ theo **từng môn**:
  file từ môn "Annales_Maths" bạn xếp vào 📁 Đề toán thì file sau của môn đó tự vào đó, còn môn khác vẫn hỏi.
  Tên môn/trang có chữ kiểu "Annales", "Interrogations", "Maths" thì nút ⭐ gợi ý luôn thư mục đề thi / toán.
- **Mỗi nhóm / cuộc trò chuyện** (Messenger, nhóm Facebook, Discord, Telegram Web…): lần đầu bạn xếp file từ nhóm đó
  vào thư mục nào, tool nhớ lại. Lần sau file từ **cùng nhóm** sẽ tự vào đúng chỗ.
- **Tên nhóm/trang khớp tên thư mục**, ví dụ nhóm "Gia đình nhà mình" hay "Family" → 👨‍👩‍👧 Ảnh gia đình: tự xếp luôn.
- Nếu bạn từng xếp file từ **3 cuộc trò chuyện / trang khác nhau** cùng một nguồn (vd Messenger, GitHub) vào cùng 1 thư mục,
  thì file từ cuộc trò chuyện mới của nguồn đó cũng tự vào thư mục ấy. Nếu bạn từng xếp vào nhiều chỗ khác nhau,
  tool sẽ hỏi chứ không đoán bừa.
- Tin nhắn hỏi và caption đều ghi `🌐 Từ: Messenger (cuộc trò chuyện …1234)` hoặc `🌐 Từ: Moodle · Cours…`.
  File tự xếp có ghi lý do, ví dụ `🤖 Tự xếp vào 🎉 Ảnh bạn bè — cùng nhóm/cuộc trò chuyện…`.

Tool lấy nguồn từ đâu:
1. **Dấu nguồn Windows gắn vào file tải bằng trình duyệt** (Zone.Identifier): địa chỉ file và trang tải.
2. **Lịch sử tải của Chrome / Edge / Cốc Cốc / Brave / Opera**: trang nào đã bấm tải, kèm tiêu đề trang
   (tên nhóm Facebook, tên khoá học Moodle…). Tool chỉ đọc mục "Đã tải xuống", đọc trên máy, không gửi đi đâu.
   Muốn tắt thì đặt `use_browser_history = no`.
3. **Thư mục của app**: Zalo PC lưu file vào `Documents\Zalo Received Files`, Telegram Desktop lưu vào
   `Downloads\Telegram Desktop`. Hai app này không ghi lại file đến từ nhóm nào, nên tool chỉ biết "từ Zalo"
   hay "từ Telegram". Tải qua bản web (chat.zalo.me, web.telegram.org) bằng Chrome thì tool biết rõ hơn.

Thư mục nhóm Messenger mới chưa có tên thì `/sort` đặt tạm là "Messenger 1234". Bấm ✏️ Đổi tên hoặc
↪️ Thư mục khác để đặt đúng tên.

### Dọn file cũ: `/sort`
Gõ `/sort` trên Telegram (hoặc `python backup.py --sort` trên máy). Tool quét các file **nằm ngay trong**
Downloads/Desktop rồi gom thành nhóm, mỗi nhóm kèm một thư mục đề xuất. Thư mục con như project hay folder giải nén
thì để nguyên. Ví dụ các nhóm:
`📸 Ảnh chụp màn hình`, `📚 Học tập` (cours, TD, TP, exam…), `🧾 Hoá đơn & giấy tờ`, `📋 CV & xin việc`, `📄 Tài liệu PDF`,
`🖼 Ảnh`, `🎬 Video`, `🗜 File nén`, `⚙️ File cài đặt`… Nhóm nào đoán ra được thư mục có sẵn thì trỏ thẳng vào thư mục đó.

Dưới mỗi nhóm có các nút:
- **✅ Xếp + backup**: tạo thư mục (nếu mới), chuyển file vào, backup dần lên topic (mỗi phút khoảng 30 file)
- **📁 Chỉ xếp**: chuyển file vào thư mục nhưng không backup. Hợp với file cài đặt hay video nặng.
- **↪️ Thư mục khác**: chọn một thư mục có sẵn cho cả nhóm
- **✏️ Đổi tên**: đặt tên khác cho thư mục mới (trả lời tin nhắn của bot)
- **⏭ Bỏ qua**: để nguyên

Xếp xong một nhóm là tool học luôn, nên lần sau gặp file tương tự nó tự xếp được.
**File mới trong `watch_dirs`** (vd Documents) → gửi lên topic **🗂 Chung**.

Mỗi file đã backup có nút **📂 Mở trên máy**: bấm trên Telegram là máy tính mở đúng thư mục và chọn sẵn file.

Những thứ khác:
- Không cần cài thư viện: chỉ cần **Python 3.8+**
- Lần đầu chỉ **ghi nhận** file đang có (không gửi ồ ạt), từ đó về sau mới xử lý file mới
- Đợi file ghi xong mới xử lý; bỏ qua file tạm, `node_modules`, `.git`…
- **Chống trùng** bằng SHA-256: đổi tên/copy/di chuyển file không bị gửi lại
- File > 50 MB tự cắt nhiều phần, ghép lại bằng `join_parts.py`
- Mất mạng, bị Telegram giới hạn tốc độ hay lỡ xoá topic thì tự xử lý; không bao giờ chạy trùng 2 bản
- Chạy ngầm khi bật máy: Windows (Startup) và Ubuntu (systemd)

## Cài đặt (~5 phút)

### 1. Tạo bot
Trên Telegram, mở **@BotFather** → `/newbot` → đặt tên → nhận **token** (dạng `123456789:AAH...`).

### 2. Tạo nhóm có Topics (để mỗi category là 1 "đoạn chat" riêng)
1. Tạo **nhóm mới** (chỉ có bạn), đặt tên vd "Tele Backup".
2. Vào cài đặt nhóm → bật **Chủ đề / Topics**.
3. Thêm bot vào nhóm → đặt làm **quản trị viên** với quyền **Quản lý chủ đề** và **Xoá tin nhắn**.

> Không cần category thì bỏ qua bước này, đặt `use_topics = no` và dùng chat riêng với bot (bấm Start).

### 3. Cấu hình
```bash
copy config.example.ini config.ini      # Windows
cp config.example.ini config.ini        # Ubuntu
```
Mở `config.ini`: dán token, sửa thư mục và **category** theo ý (thêm bao nhiêu cũng được):
```ini
[category: Công việc]
icon = 💼
auto = *.docx *.xlsx *.pptx        ; tự xếp, không hỏi (tuỳ chọn)

[category: Ảnh gia đình]
icon = 👨‍👩‍👧
```
`chat_id` cứ để trống: lần chạy đầu tool tự tìm nhóm đã bật Topics mà bot đang ở và ghi luôn vào `config.ini`.
Rồi chạy:
```bash
python backup.py --test          # tự tìm chat_id, tạo topic cho từng category + nhắn thử
python backup.py                 # chạy (Ctrl+C để dừng)
```
> Windows: gõ `python` không được thì dùng `py`.

### 4. Cho chạy ngầm mỗi khi bật máy
**Windows:** nhấp đúp `install_autostart_windows.bat` (gỡ: `uninstall_autostart_windows.bat`). Cập nhật code xong thì chạy lại file này để khởi động lại tool.

**Ubuntu:**
```bash
mkdir -p ~/.config/systemd/user
cp tele-backup.service ~/.config/systemd/user/   # sửa ExecStart nếu repo không nằm ở ~/tele-backup
systemctl --user daemon-reload
systemctl --user enable --now tele-backup
journalctl --user -u tele-backup -f              # xem log
```

> Nút bấm trên Telegram chỉ có tác dụng khi tool **đang chạy** trên máy. Bấm lúc máy tắt thì lần bật sau
> (trong vòng 24 giờ) tool vẫn xử lý.

## Các lệnh

| Lệnh | Tác dụng |
|---|---|
| `python backup.py` | Chạy liên tục |
| `python backup.py --once` | Xử lý nút đã bấm + quét 1 lần rồi thoát |
| `python backup.py --status` | Đã gửi bao nhiêu file, bao nhiêu file đang chờ chọn |
| `python backup.py --test` | Tạo topic + nhắn thử vào từng topic |
| `python backup.py --get-chat-id` | Lấy chat_id |
| `python backup.py --upload-existing` | Với thư mục chưa quét lần nào: gửi luôn file đang có |
| `python join_parts.py <thư mục>` | Ghép file bị cắt nhiều phần |
| `/new Tên` (trên Telegram) | Tạo thư mục mới: folder trên máy + topic |
| `/list` (trên Telegram) | Xem các thư mục |
| `/sort` (trên Telegram) hoặc `python backup.py --sort` | Dọn file cũ: gom nhóm + đề xuất thư mục |

## Kiểm tra "file đã có trên máy chưa" hoạt động thế nào
Tool nhớ kích thước của mọi file trong `inbox_dirs`, `watch_dirs`, các folder category và `index_dirs`.
Khi có file mới, nó chỉ tính SHA-256 những file **cùng kích thước** để so nội dung, nên rất nhanh.
Muốn dò rộng hơn (vd cả ổ `D:\`) thì thêm vào `index_dirs`; thư mục đó chỉ được lập chỉ mục, không upload.

## Lấy lại file bị cắt nhiều phần
File > 49 MB được gửi thành `ten_file.part001of004`… Tải **đủ** các phần về 1 thư mục rồi chạy:
```bash
python join_parts.py "C:\Users\<bạn>\Downloads\Telegram Desktop"
```
16 ký tự sha256 in ra trùng với dòng 🔑 trong caption là file nguyên vẹn.

## Lưu ý
- **Giữ bí mật `bot_token`**: ai có token là lấy được file trong nhóm. `config.ini` đã nằm trong `.gitignore`.
- Nhóm Telegram lưu trên cloud, **không mã hoá đầu-cuối**. Đừng backup mật khẩu hay giấy tờ quá nhạy cảm
  (hoặc nén có mật khẩu trước).
- Bot chỉ gửi được file ≤ 50 MB mỗi lần nên tool tự cắt. Muốn gửi nguyên file tới 2 GB thì phải tự chạy
  [Local Bot API server](https://github.com/tdlib/telegram-bot-api) và đổi `api_base`.
- Telegram chỉ cho bot xoá tin nhắn trong vòng 48 giờ. File để quá 48 giờ mới phân loại thì tin nhắn cũ
  trong "Cần phân loại" được đánh dấu ✅ thay vì xoá.
- Lỡ xoá topic của category thì lần gửi sau tool tự tạo lại.
- Windows 11 bật OneDrive thì Desktop/Documents nằm ở `C:\Users\<bạn>\OneDrive\...`; tool tự dò ra.
- Ubuntu tiếng Pháp: thư mục là `~/Bureau`, `~/Téléchargements`.
- Log ở `tele-backup.log`, trạng thái ở `state.db`. Xoá `state.db` thì tool coi như chạy lần đầu.

## Cấu trúc
```
backup.py                       chương trình chính
join_parts.py                   ghép file bị cắt
config.example.ini              mẫu cấu hình → copy thành config.ini
install_autostart_windows.bat   chạy ngầm cùng Windows
uninstall_autostart_windows.bat gỡ chạy ngầm
tele-backup.service             service systemd cho Ubuntu
```
