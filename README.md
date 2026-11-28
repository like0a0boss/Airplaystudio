# AirPlay Studio Pro 🎵

AirPlay Studio Pro là ứng dụng truyền và nhận âm thanh AirPlay (AirPlay 1 & 2) kết hợp bộ xử lý DSP Audio (Equalizer, Reverb, Compressor, Limiter, Virtual Surround) và giao diện trực quan hỗ trợ cả Desktop (pywebview) lẫn Web Browser.

## ✨ Tính năng chính

- **AirPlay Receiver**: Nhận luồng âm thanh AirPlay từ iPhone, iPad, Mac và các thiết bị Apple truyền tới PC với chất lượng cao.
- **AirPlay Sender / Sonos Cast**: Phát nhạc từ PC tới các thiết bị Apple TV, HomePod, loa Sonos hoặc loa hỗ trợ AirPlay.
- **Bộ xử lý âm thanh chuyên nghiệp (DSP)**:
  - 10-Band Parametric Equalizer với các preset (Vocal, Bass Boost, Flat, Acoustic, EDM...).
  - Dynamic Range Compression & Peak Limiting chống méo tiếng.
  - Virtual Surround / Spatializer tái tạo không gian sân khấu.
  - 3D Reverb Room Acoustic Simulation.
- **Giao diện hiện đại**:
  - Giao diện Dark/Cyberpunk Audio Studio mượt mà.
  - Real-time Audio Spectrum & Level Metering (Canvas 60fps).
  - Trình phát danh sách bài hát (MP3, FLAC, WAV, M4A, AAC, ALAC, OGG, OPUS...).

## 🚀 Cài đặt & Chạy

### Yêu cầu
- Windows 10/11 (64-bit)
- Python 3.11+

### Cài đặt môi trường
```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### Khởi chạy ứng dụng
- **Chế độ Desktop (Khuyên dùng)**:
  ```bash
  python run.py
  ```
  Hoặc click đúp file `Launch_AirPlayStudio.bat`.

- **Chế độ Headless / Web Browser**:
  ```bash
  python run.py --web --port 8080
  ```

## 🛠 Đóng gói PyInstaller (.exe)
```bash
pyinstaller AirPlayStudioPro.spec
```
File thực thi độc lập sẽ nằm trong thư mục `dist/AirPlayStudioPro/`.
