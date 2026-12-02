# ORVIX — Campus CCTV Alerting · Pilot

AI-powered campus CCTV alerting pilot built with FastAPI, OpenCV, YOLOv8n + ByteTrack, SQLite, and vanilla HTML/CSS/JS. Runs on CPU.

## Features
- **Encrypted Camera Registry**: RTSP URLs and local paths are stored Fernet-encrypted (`data/fernet.key`) and decrypted only inside the capture worker.
- **Resilient Stream Workers**: Dedicated capture thread per camera with 5s FFMPEG open/read timeouts, `rtsp_transport;tcp`, exponential backoff (`5 -> 10 -> 30 -> 60 -> 300s`), local file looping paced to FPS, and a ~20s rolling JPEG buffer.
- **Per-Camera AI Tracking**: Isolated `YOLO("data/yolov8n.pt")` + ByteTrack instance per camera running at configurable AI FPS (`1–10`).
- **Restricted Zone & Schedule Engine**: Normalised polygon zones, bottom-centre foot-point ray-casting for people (`class 0`), continuous dwell timing, midnight-crossing IST (`Asia/Kolkata`) schedules, per-(rule, camera) cooldown (`ORVIX_COOLDOWN_S`), annotated snapshots, and pre/post-event evidence clip recording.
- **Role-Based Live Dashboard**: HMAC-signed session cookies, PBKDF2 password hashing, `admin`/`operator`/`viewer` roles, live MJPEG feeds with overlay toggle, WebSocket real-time alerts, and an interactive HTML5 canvas zone drawer.

## Quick Start

1. **Create a virtual environment and install CPU dependencies**:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. **Download sample video and YOLOv8n weights**:
   ```powershell
   .\.venv\Scripts\python.exe scripts/get_assets.py
   ```

3. **Run the server** (use `ORVIX_IGNORE_SCHEDULE=1` during daytime demos so after-hours rules trigger immediately):
   ```powershell
   $env:ORVIX_IGNORE_SCHEDULE="1"
   .\.venv\Scripts\uvicorn.exe app:app --host 127.0.0.1 --port 8000
   ```

4. Open http://127.0.0.1:8000 and log in with one of the seeded pilot accounts:
   - `admin` / `admin123` (full access: cameras, rules, alerts)
   - `operator` / `operator123` (monitor + acknowledge/resolve alerts)
   - `viewer` / `viewer123` (read-only monitor)

## Environment Variables
- `ORVIX_IGNORE_SCHEDULE=1` — Treat all enabled rules as inside schedule.
- `ORVIX_COOLDOWN_S=300` — Cooldown seconds per `(rule, camera)` between alerts.
- `ORVIX_PRE_EVENT_S=10` — Seconds of pre-alert buffered footage in evidence clips.
- `ORVIX_POST_EVENT_S=8` — Seconds of post-alert footage recorded into evidence clips.
- `ORVIX_SESSION_SECRET` — Optional explicit secret for signing session cookies.
