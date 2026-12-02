"""Sprint 1: Camera registry, stream workers, health tracking, and 20s JPEG rolling buffer."""

from __future__ import annotations

import os

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from orvix import db
from orvix.config import JPEG_QUALITY, ROLLING_BUFFER_S, now_ist
from orvix.security import decrypt_url

BACKOFF_SCHEDULE_S = [5, 10, 30, 60, 300]
OPEN_TIMEOUT_MS = 5000
READ_TIMEOUT_MS = 5000


def _is_local_file(url: str) -> bool:
    if "://" in url:
        return False
    return Path(url).is_file()


class StreamWorker:
    """Dedicated capture thread for a single enabled camera."""

    def __init__(self, camera_row: dict[str, Any]) -> None:
        self.camera_id: int = int(camera_row["id"])
        self.name: str = camera_row["name"]
        self.location: str = camera_row.get("location", "")
        self.url_enc: str = camera_row["url_enc"]
        self.url_hint: str = camera_row.get("url_hint", "")
        self.ai_fps: int = int(camera_row.get("ai_fps", 5))

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        # Frame + rolling JPEG buffer
        self._latest_frame: np.ndarray | None = None
        self._latest_jpeg: bytes | None = None
        self._latest_ts: float = 0.0
        self._buffer: deque[tuple[float, bytes]] = deque()

        # Health metrics
        self._status: str = "connecting"
        self._measured_fps: float = 0.0
        self._resolution: str = ""
        self._last_frame_time: str | None = None
        self._reconnect_count: int = 0
        self._last_error: str = ""
        self._next_retry_time: str | None = None
        self._fps_timestamps: deque[float] = deque(maxlen=30)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"orvix-stream-{self.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def update_metadata(self, camera_row: dict[str, Any]) -> None:
        with self._lock:
            self.name = camera_row["name"]
            self.location = camera_row.get("location", "")
            self.url_hint = camera_row.get("url_hint", "")
            self.ai_fps = int(camera_row.get("ai_fps", 5))

    def get_latest_frame(self) -> tuple[np.ndarray | None, bytes | None, float]:
        with self._lock:
            frame = self._latest_frame.copy() if self._latest_frame is not None else None
            return frame, self._latest_jpeg, self._latest_ts

    def get_buffer_slice(self, start_ts: float, end_ts: float | None = None) -> list[tuple[float, bytes]]:
        with self._lock:
            if end_ts is None:
                return [(ts, jb) for ts, jb in self._buffer if ts >= start_ts]
            return [(ts, jb) for ts, jb in self._buffer if start_ts <= ts <= end_ts]

    def get_health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "camera_id": self.camera_id,
                "name": self.name,
                "location": self.location,
                "url_hint": self.url_hint,
                "ai_fps": self.ai_fps,
                "status": self._status,
                "measured_fps": round(self._measured_fps, 1),
                "resolution": self._resolution or "unknown",
                "last_frame_time": self._last_frame_time,
                "reconnect_count": self._reconnect_count,
                "last_error": self._last_error,
                "next_retry_time": self._next_retry_time,
                "buffer_frames": len(self._buffer),
            }

    def _open_capture(self, url: str) -> cv2.VideoCapture:
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
        params = [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
            OPEN_TIMEOUT_MS,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC,
            READ_TIMEOUT_MS,
        ]
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)
        if not cap.isOpened() and _is_local_file(url):
            cap.release()
            cap = cv2.VideoCapture(url)
        return cap

    def _run(self) -> None:
        backoff_idx = 0
        had_connection = False

        while not self._stop_event.is_set():
            with self._lock:
                self._status = "connecting"
                self._next_retry_time = None

            try:
                # Decrypt URL only inside the worker right before opening capture
                url = decrypt_url(self.url_enc)
            except Exception as exc:
                with self._lock:
                    self._status = "offline"
                    self._last_error = f"URL decryption failed: {exc}"
                self._sleep_backoff(backoff_idx)
                backoff_idx = min(backoff_idx + 1, len(BACKOFF_SCHEDULE_S) - 1)
                continue

            is_file = _is_local_file(url)
            if not is_file and "://" not in url and not Path(url).exists():
                with self._lock:
                    self._status = "offline"
                    self._last_error = f"File not found: {Path(url).name}"
                    self._reconnect_count += 1
                wait_s = BACKOFF_SCHEDULE_S[backoff_idx]
                backoff_idx = min(backoff_idx + 1, len(BACKOFF_SCHEDULE_S) - 1)
                self._wait_retry(wait_s)
                continue

            cap: cv2.VideoCapture | None = None
            try:
                cap = self._open_capture(url)
                if not cap.isOpened():
                    raise RuntimeError("Failed to open video stream")

                file_fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
                if file_fps <= 0 or file_fps > 120:
                    file_fps = 15.0
                frame_interval = (1.0 / file_fps) if is_file else 0.0

                # Successful connection resets backoff
                backoff_idx = 0
                had_connection = True
                with self._lock:
                    self._status = "online"
                    self._last_error = ""
                    self._next_retry_time = None

                next_read_at = time.monotonic()

                while not self._stop_event.is_set():
                    if is_file:
                        now_mono = time.monotonic()
                        if now_mono < next_read_at:
                            self._stop_event.wait(min(0.05, next_read_at - now_mono))
                            continue
                        next_read_at = max(now_mono, next_read_at + frame_interval)

                    ok, frame = cap.read()
                    if not ok or frame is None:
                        if is_file:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            ok, frame = cap.read()
                            if ok and frame is not None:
                                self._record_frame(frame)
                                continue
                        raise RuntimeError("Stream read timeout or EOF")

                    self._record_frame(frame)

            except Exception as exc:
                with self._lock:
                    self._status = "offline"
                    self._last_error = str(exc)
                    if had_connection or self._reconnect_count >= 0:
                        self._reconnect_count += 1
                wait_s = BACKOFF_SCHEDULE_S[backoff_idx]
                backoff_idx = min(backoff_idx + 1, len(BACKOFF_SCHEDULE_S) - 1)
                self._wait_retry(wait_s)
            finally:
                if cap is not None:
                    cap.release()

    def _record_frame(self, frame: np.ndarray) -> None:
        ts = time.time()
        h, w = frame.shape[:2]
        ok, enc = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
        jpeg_bytes = enc.tobytes() if ok else b""

        with self._lock:
            self._latest_frame = frame
            if jpeg_bytes:
                self._latest_jpeg = jpeg_bytes
                self._buffer.append((ts, jpeg_bytes))
                cutoff = ts - ROLLING_BUFFER_S
                while self._buffer and self._buffer[0][0] < cutoff:
                    self._buffer.popleft()
            self._latest_ts = ts
            self._resolution = f"{w}x{h}"
            self._last_frame_time = now_ist().isoformat()
            self._status = "online"

            self._fps_timestamps.append(ts)
            if len(self._fps_timestamps) >= 2:
                span = self._fps_timestamps[-1] - self._fps_timestamps[0]
                if span > 0:
                    self._measured_fps = (len(self._fps_timestamps) - 1) / span

    def _wait_retry(self, wait_s: int) -> None:
        retry_dt = now_ist().timestamp() + wait_s
        from datetime import datetime
        from orvix.config import IST

        retry_iso = datetime.fromtimestamp(retry_dt, tz=IST).isoformat()
        with self._lock:
            self._next_retry_time = retry_iso
        self._stop_event.wait(wait_s)


class StreamManager:
    """Manages StreamWorker lifecycles synced with the cameras table."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._workers: dict[int, StreamWorker] = {}

    def start(self) -> None:
        self.sync_from_db()

    def stop(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.stop()

    def sync_from_db(self) -> None:
        cameras = db.list_cameras(include_encrypted=True)
        enabled_map = {int(c["id"]): c for c in cameras if c["enabled"]}

        with self._lock:
            # Stop removed or disabled cameras
            for cam_id in list(self._workers.keys()):
                if cam_id not in enabled_map:
                    worker = self._workers.pop(cam_id)
                    worker.stop()

            # Start new or restart URL-changed cameras
            for cam_id, cam_row in enabled_map.items():
                existing = self._workers.get(cam_id)
                if existing is not None:
                    if existing.url_enc != cam_row["url_enc"]:
                        existing.stop()
                        worker = StreamWorker(cam_row)
                        self._workers[cam_id] = worker
                        worker.start()
                    else:
                        existing.update_metadata(cam_row)
                else:
                    worker = StreamWorker(cam_row)
                    self._workers[cam_id] = worker
                    worker.start()

    def get_worker(self, camera_id: int) -> StreamWorker | None:
        with self._lock:
            return self._workers.get(camera_id)

    def list_health(self) -> list[dict[str, Any]]:
        cameras = db.list_cameras(include_encrypted=False)
        with self._lock:
            results: list[dict[str, Any]] = []
            for cam in cameras:
                cam_id = int(cam["id"])
                worker = self._workers.get(cam_id)
                if worker is not None:
                    info = worker.get_health()
                    info["enabled"] = True
                else:
                    info = {
                        "camera_id": cam_id,
                        "name": cam["name"],
                        "location": cam.get("location", ""),
                        "url_hint": cam.get("url_hint", ""),
                        "ai_fps": cam["ai_fps"],
                        "enabled": False,
                        "status": "disabled",
                        "measured_fps": 0.0,
                        "resolution": "unknown",
                        "last_frame_time": None,
                        "reconnect_count": 0,
                        "last_error": "",
                        "next_retry_time": None,
                        "buffer_frames": 0,
                    }
                results.append(info)
            return results
