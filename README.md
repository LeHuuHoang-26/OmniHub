# OmniHub

Bộ ứng dụng desktop Windows hợp nhất chạy trên nền **PyWebView + FastAPI Core Daemon**, tối ưu tài nguyên RAM/VRAM với kiến trúc worker ngủ đông tự động.

Repo: https://github.com/LeHuuHoang-26/OmniHub

## Tính năng chính

1. **LumiScan — Quản lý Thời khóa biểu Đại học**
   - **Tách riêng Nhập Excel / CSV (`0 MB OCR`):** Đọc trực tiếp file lịch học / danh sách học phần.
   - **Capture & Ảnh:** Chụp vùng màn hình trực tiếp, dán ảnh (`Ctrl + V`) hoặc chọn nhiều ảnh liên tiếp; `OCR Worker` chạy tiến trình riêng và tự tắt sau thời gian rảnh.
   - **Cộng dồn thông minh (`smart_merge`):** Gộp dữ liệu từ cả Excel và nhiều lần Capture vào cùng thời khóa biểu mà không trùng buổi học/tuần học.
   - **Hiển thị linh hoạt:** Tự co giãn lịch vừa khung màn hình (`Cài đặt → Hiển thị`), hỗ trợ nền Kem sáng / Ca cao tối, xuất `PNG`, `.ICS`, `CSV`, và hỏi đáp lịch học / chuẩn hóa tên môn bằng AI Local.

2. **Telegram Media Downloader**
   - **Lazy Connect:** Chỉ kết nối `Telethon` khi mở tab Telegram hoặc tải file; tự ngắt kết nối khi rảnh và giới hạn cache đĩa LRU (mặc định 100 MB).
   - **Tải & Preview tốc độ cao:** Bộ nhớ đệm message/dialog trong RAM, ảnh blur nội tuyến (`thumb_blur`), prefetch thumbnail nền, Lightbox hiển thị thumbnail trước + prefetch mục kế tiếp, và 512 KB stream head cache cho video.
   - Duyệt kênh/nhóm (kể cả kênh khóa lưu `noforwards`), dán link tin nhắn/album hàng loạt, tự chuyển video về MP4 (H.264 + AAC) qua FFmpeg.

3. **Facebook Downloader & Preview**
   - **Dán link thủ công (không tự bắt clipboard):** Hỗ trợ Reels, Video, Watch, Photo, Share URLs và nhiều link cùng lúc.
   - **Xem trước siêu tốc 2 tầng & Lightbox:** Tự động quét metadata/video/ảnh bằng HTML fast-probe (`httpx` connection pool + regex), chỉ gọi `yt-dlp` ở tiến trình con khi cần, proxy `HTTP Range` tua video mượt và cache thumbnail trên đĩa.

4. **OmniMediaSaver Companion (`127.0.0.1:17892`) & Browser Extension**
   - Dịch vụ nền nhúng chung trong Core Daemon, bật/tắt trực tiếp từ System Tray hoặc tab **Extension**.
   - Mã nguồn extension trình duyệt nằm sẵn trong thư mục `extension/`.

5. **AI Local Worker (`llama-server`, tùy chọn)**
   - Ngủ đông `0 MB RAM / 0 MB VRAM` khi không dùng, tự kiểm tra VRAM trống qua `nvidia-smi` (VRAM Guard mặc định `2200 MB`), tự fallback sang CPU khi thiếu VRAM và tự tắt sau thời gian rảnh.

---

## Kiến trúc tối ưu tài nguyên

- **Ephemeral PyWebView (`ui_window.py`):** Khi bấm `X` đóng cửa sổ, tiến trình WebView2 thoát hoàn toàn để giải phóng 100% RAM giao diện (~150+ MB), trong khi Core Daemon + System Tray (`omnihub.py`) vẫn giữ trạng thái nhẹ ở khay hệ thống.
- **Zero-Bloat Daemon (`hub_app.py`):** Daemon nền không nạp trực tiếp `rapidocr`, `onnxruntime`, `cv2`, `numpy`, `yt_dlp` hay `webview`. Tác vụ nặng chạy ở worker/subprocess cô lập thuộc Windows Job Object (`KillOnJobClose`).
- **Resource Manager (`core/resource_manager.py`):** Điều phối semaphore tải/FFmpeg, tự thu hồi worker hết TTL, tự ngắt Telegram khi rảnh và dọn LRU cache `thumbs` / `previews` / `fb_thumbs`.

---

## Cài đặt

### 1. Clone & cài đặt thư viện Python

```powershell
git clone https://github.com/LeHuuHoang-26/OmniHub.git
cd OmniHub
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Thành phần mở rộng (tùy chọn)

- **FFmpeg:** Cài `ffmpeg` vào `PATH` hoặc đặt `ffmpeg.exe` vào `bin/ffmpeg.exe` (dùng để ghép/chuẩn hóa MP4 cho Telegram & Facebook).
- **Deno (`yt-dlp` JS runtime):** Đặt `deno.exe` vào `bin/deno.exe` (hoặc cài vào `PATH`).
- **LumiScan OCR tiếng Việt:** Đặt `viesvtr_v7.onnx` vào `models/viesvtr_v7.onnx`.
- **AI Local:** Đặt `llama-server.exe` (bản `llama.cpp` Windows Vulkan/CUDA) vào `bin/llama/llama-server.exe` và model `.gguf` (khuyên dùng `qwen2.5-3b-instruct-q4_k_m.gguf`) vào `models/`.
- **Browser Extension:** Mở `chrome://extensions` hoặc `edge://extensions` → bật **Developer mode** → **Load unpacked** → chọn thư mục `extension/` trong dự án.

---

## Khởi chạy & Kiểm thử

- **Mở giao diện chính:** chạy `start_omnihub.bat` (hoặc `pythonw.exe omnihub.py`).
- **Chạy ẩn dưới System Tray:** chạy `start_minimized.bat`.
- **Tạo shortcut Desktop / Start Menu:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\create_shortcut.ps1
  ```
- **Chạy bộ test tự động:**
  ```powershell
  .\.venv\Scripts\python.exe -m unittest tests\test_omnihub.py -v
  ```

---

## Bảo mật & Quyền riêng tư

- Các thư mục/tệp chứa thông tin cá nhân và tài nguyên nặng (`data/`, `*.session`, `cookies.txt`, `bin/`, `models/`, `.venv/`) đã được loại trừ trong `.gitignore`.
- Không chia sẻ tệp `data/telegram/telegram.session` hoặc `data/telegram/config.json` lên repo công khai và không dùng đồng thời 1 tệp `.session` trên nhiều máy khác nhau.
