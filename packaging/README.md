# Đóng gói OmniHub thành tệp `.exe` (Windows Portable)

Thư mục này chứa cấu hình đóng gói **OmniHub** thành ứng dụng Windows độc lập (`OmniHub.exe`) không cần máy người dùng cài sẵn Python.

## Cách build
Chạy lệnh sau trong PowerShell từ thư mục gốc `OmniHub`:

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\build_exe.ps1
```

## Kết quả đầu ra (không đẩy lên Git — đã nằm trong `.gitignore`)
- `dist\OmniHub\OmniHub.exe`: Bản chạy trực tiếp (kiểu **onedir** — mở nhanh, không giải nén rác vào `%TEMP%`).
- `release\OmniHub-Portable-win64.zip`: Tệp nén sạch sẵn sàng tải lên GitHub Releases để người dùng tải về, giải nén và chạy ngay.
- Dữ liệu cá nhân (`data/`), mô hình AI (`models/`), extension và tệp bí mật (`.env`, `cookies.txt`) **không bao giờ** bị đóng gói kèm.
