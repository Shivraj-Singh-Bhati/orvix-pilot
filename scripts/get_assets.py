"""Download sample video and YOLOv8n weights into data/."""

from __future__ import annotations

import shutil
import sys
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

ASSETS = [
    (
        "https://raw.githubusercontent.com/opencv/opencv/4.x/samples/data/vtest.avi",
        DATA_DIR / "vtest.avi",
    ),
    (
        "https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt",
        DATA_DIR / "yolov8n.pt",
    ),
]


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        print(f"[skip] {dest} already exists ({dest.stat().st_size:,} bytes)")
        return

    tmp_dest = dest.with_suffix(dest.suffix + ".part")
    print(f"[download] {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "orvix-pilot-assets/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp_dest.open("wb") as out:
        shutil.copyfileobj(resp, out)
    tmp_dest.replace(dest)
    print(f"[done] {dest} ({dest.stat().st_size:,} bytes)")


def main() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "clips").mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "snapshots").mkdir(parents=True, exist_ok=True)
    for url, dest in ASSETS:
        download_file(url, dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
