# OmniHub Desktop (Native Rust + Tauri/Wry WebView2)

Phiên bản viết lại hoàn toàn bằng **Rust** (không cần Python, không cần `.NET CLR` / `pythonnet`, không cần OpenCV `155 MB`):
- **Giao diện native Windows**: `tao` + `wry` (Edge WebView2) + `tray-icon` + `global-hotkey` + `rfd` — tái sử dụng 100% UI HTML/CSS/JS hiện có.
- **LumiScan**: Đọc Excel (`.xlsx`/`.xls`/`.csv`) bằng `calamine` thuần Rust + nhận diện OCR tiếng Việt offline bằng `ort` (ONNX Runtime load-dynamic + `viesvtr_v7.onnx`).
- **Bot Runner**: Chạy bot ngầm với Windows Job Object (`KILL_ON_JOB_CLOSE`), `[OMNIHUB_BOT_UI]` manifest, log ring-buffer & chat proxy.
- **Companion (`:17892`) & Extensions**: Quản lý nhiều extension, đóng gói ZIP thuần Rust.
- **LnkScan**: Quét link HTML/bài viết Markdown/ảnh/video + xử lý đổi độ phân giải/định dạng ảnh (PNG/JPG/WebP) trực tiếp bằng `image` crate.
- **Telegram Media Downloader**: Kết nối MTProto thuần Rust qua `grammers-client` (tăng tốc AES native tương đương `cryptg`).

## Cách build & đóng gói Release (Setup EXE + Portable ZIP)
```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\build_release.ps1
```
Tùy chọn:
- Mặc định: build `omnihub.exe` và đóng gói đồng thời **Core ZIP**, **Full ZIP** (kèm OCR tiếng Việt nếu có sẵn `bin/onnxruntime.dll` + `models/viesvtr_v7.onnx`) và bộ cài gộp **`release\OmniHub-Setup-win64.exe`**.
- `-SkipCargo` / `-SkipZip` / `-SkipSetup`: bỏ qua từng bước tương ứng khi đóng gói nhanh.
