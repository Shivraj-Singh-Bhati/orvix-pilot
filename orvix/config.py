"""Configuration, paths, IST timezone, and environment flags."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("ORVIX_DATA_DIR", str(BASE_DIR / "data")))
CLIPS_DIR = DATA_DIR / "clips"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
STATIC_DIR = BASE_DIR / "static"

DB_PATH = DATA_DIR / "orvix.db"
FERNET_KEY_PATH = DATA_DIR / "fernet.key"
MODEL_PATH = Path(os.environ.get("ORVIX_MODEL_PATH", str(DATA_DIR / "yolov8n.pt")))
SAMPLE_VIDEO_PATH = DATA_DIR / "vtest.avi"

# Environment flags
COOLDOWN_S = float(os.environ.get("ORVIX_COOLDOWN_S", "300"))
IGNORE_SCHEDULE = os.environ.get("ORVIX_IGNORE_SCHEDULE", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
SESSION_SECRET = os.environ.get("ORVIX_SESSION_SECRET", "")
SESSION_COOKIE_NAME = "orvix_session"
SESSION_TTL_S = int(os.environ.get("ORVIX_SESSION_TTL_S", str(12 * 3600)))

# Stream & evidence clip parameters
ROLLING_BUFFER_S = float(os.environ.get("ORVIX_BUFFER_S", "20"))
PRE_EVENT_S = float(os.environ.get("ORVIX_PRE_EVENT_S", "10"))
POST_EVENT_S = float(os.environ.get("ORVIX_POST_EVENT_S", "8"))
TRACK_PRUNE_S = float(os.environ.get("ORVIX_TRACK_PRUNE_S", "3"))
JPEG_QUALITY = int(os.environ.get("ORVIX_JPEG_QUALITY", "80"))


def ensure_data_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)


def now_ist() -> datetime:
    return datetime.now(IST)
