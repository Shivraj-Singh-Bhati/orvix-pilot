"""Sprint 3: Zone/schedule/dwell rule engine, annotated snapshots, and evidence clip recorder."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from orvix import db
from orvix.config import (
    CLIPS_DIR,
    COOLDOWN_S,
    IGNORE_SCHEDULE,
    IST,
    POST_EVENT_S,
    PRE_EVENT_S,
    SNAPSHOTS_DIR,
    TRACK_PRUNE_S,
    ensure_data_dirs,
    now_ist,
)
from orvix.streams import StreamManager


def point_in_polygon(x: float, y: float, polygon: list[list[float]]) -> bool:
    """Ray-casting point-in-polygon check in normalised [0, 1] coordinates."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(polygon[i][0]), float(polygon[i][1])
        xj, yj = float(polygon[j][0]), float(polygon[j][1])
        intersects = ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / ((yj - yi) + 1e-12) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


def _parse_hhmm(hhmm: str) -> int:
    parts = hhmm.strip().split(":")
    h = int(parts[0])
    m = int(parts[1])
    return (h % 24) * 60 + (m % 60)


def is_in_schedule(start_time: str, end_time: str, dt: datetime | None = None) -> bool:
    """Return True if dt (IST) falls within [start_time, end_time), supporting midnight wrap."""
    if IGNORE_SCHEDULE:
        return True
    try:
        start_m = _parse_hhmm(start_time)
        end_m = _parse_hhmm(end_time)
    except Exception:
        return True
    if start_m == end_m:
        return True
    current_dt = dt.astimezone(IST) if dt is not None else now_ist()
    now_m = current_dt.hour * 60 + current_dt.minute
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def draw_overlays(
    frame: np.ndarray,
    *,
    rules: list[dict[str, Any]],
    detections: list[dict[str, Any]],
    highlight_rule_id: int | None = None,
    highlight_track_id: int | None = None,
) -> np.ndarray:
    """Draw restricted zones, detection boxes, track IDs, and person foot points."""
    canvas = frame.copy()
    h, w = canvas.shape[:2]

    # Draw zones
    overlay = canvas.copy()
    for rule in rules:
        zone = rule.get("zone") or []
        if len(zone) < 3:
            continue
        pts = np.array([[int(px * w), int(py * h)] for px, py in zone], dtype=np.int32)
        is_hit = highlight_rule_id is not None and int(rule["id"]) == int(highlight_rule_id)
        color = (0, 60, 255) if is_hit else (0, 200, 255)
        cv2.fillPoly(overlay, [pts], color)
        cv2.polylines(canvas, [pts], isClosed=True, color=color, thickness=2)
        label_pt = tuple(pts[0])
        cv2.putText(
            canvas,
            rule["name"],
            (int(label_pt[0]), max(18, int(label_pt[1]) - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.52,
            color,
            2,
            cv2.LINE_AA,
        )
    cv2.addWeighted(overlay, 0.18, canvas, 0.82, 0, canvas)

    # Draw detections
    for det in detections:
        x1n, y1n, x2n, y2n = det["box"]
        x1, y1, x2, y2 = int(x1n * w), int(y1n * h), int(x2n * w), int(y2n * h)
        tid = int(det["track_id"])
        cid = int(det["class_id"])
        is_alert_person = (
            highlight_track_id is not None
            and tid == int(highlight_track_id)
            and cid == 0
        )
        color = (0, 0, 255) if is_alert_person else ((40, 220, 120) if cid == 0 else (200, 180, 60))
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
        label = f"#{tid} {det['class_name']} {det['conf']:.2f}"
        cv2.putText(
            canvas,
            label,
            (x1, max(16, y1 - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.48,
            color,
            1,
            cv2.LINE_AA,
        )
        if cid == 0:
            fx, fy = int(((x1n + x2n) / 2.0) * w), int(y2n * h)
            cv2.circle(canvas, (fx, fy), 5, (0, 255, 255), -1)

    return canvas


class RuleEngine:
    """Evaluates dwell rules over ByteTrack person detections and spawns evidence clips."""

    def __init__(
        self,
        stream_manager: StreamManager,
        on_alert_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.stream_manager = stream_manager
        self.on_alert_event = on_alert_event
        self._lock = threading.Lock()
        self._rules_cache: list[dict[str, Any]] = []
        self._rules_loaded_at: float = 0.0

        # Dwell state per (rule_id, track_id): {"entered_at": float, "last_seen": float}
        self._dwell_state: dict[tuple[int, int], dict[str, float]] = {}
        # Tracks already alerted per (rule_id, track_id) -> last_seen_ts
        self._alerted_tracks: dict[tuple[int, int], float] = {}
        # Cooldown per (rule_id, camera_id) -> last_alert_ts
        self._last_cooldown: dict[tuple[int, int], float] = {}
        self._stop_event = threading.Event()

    def reload_rules(self) -> None:
        rules = db.list_rules()
        with self._lock:
            self._rules_cache = rules
            self._rules_loaded_at = time.monotonic()

    def stop(self) -> None:
        self._stop_event.set()

    def _get_rules_for_camera(self, camera_id: int) -> list[dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            if now_mono - self._rules_loaded_at > 2.0:
                self._rules_cache = db.list_rules()
                self._rules_loaded_at = now_mono
            return [r for r in self._rules_cache if r["enabled"] and int(r["camera_id"]) == int(camera_id)]

    def evaluate(
        self,
        *,
        camera_id: int,
        camera_name: str,
        frame: np.ndarray,
        detections: list[dict[str, Any]],
        now_ts: float,
    ) -> None:
        rules = self._get_rules_for_camera(camera_id)
        if not rules:
            return

        now_dt = now_ist()
        people = [d for d in detections if int(d["class_id"]) == 0 and int(d["track_id"]) >= 0]
        triggers: list[tuple[dict[str, Any], int, float]] = []

        with self._lock:
            for rule in rules:
                rule_id = int(rule["id"])
                active_schedule = is_in_schedule(rule["start_time"], rule["end_time"], now_dt)
                zone = rule["zone"]
                min_dwell = float(rule["min_dwell_s"])

                for person in people:
                    tid = int(person["track_id"])
                    key = (rule_id, tid)
                    x1, _, x2, y2 = person["box"]
                    fx = (float(x1) + float(x2)) / 2.0
                    fy = float(y2)
                    inside = point_in_polygon(fx, fy, zone)

                    if key in self._alerted_tracks:
                        self._alerted_tracks[key] = now_ts
                        continue

                    if inside and active_schedule:
                        entry = self._dwell_state.get(key)
                        if entry is None:
                            self._dwell_state[key] = {"entered_at": now_ts, "last_seen": now_ts}
                            dwell_s = 0.0
                        else:
                            entry["last_seen"] = now_ts
                            dwell_s = now_ts - entry["entered_at"]

                        if dwell_s >= min_dwell:
                            cd_key = (rule_id, int(camera_id))
                            last_cd = self._last_cooldown.get(cd_key, 0.0)
                            if now_ts - last_cd >= COOLDOWN_S:
                                self._last_cooldown[cd_key] = now_ts
                                self._alerted_tracks[key] = now_ts
                                self._dwell_state.pop(key, None)
                                triggers.append((rule, tid, dwell_s))
                            else:
                                # Still mark track alerted so it doesn't spam once cooldown ends unless re-entered
                                pass
                    else:
                        # Outside or outside schedule resets continuous dwell
                        self._dwell_state.pop(key, None)

            # Prune tracks not seen for TRACK_PRUNE_S (3 s)
            prune_before = now_ts - TRACK_PRUNE_S
            for key in [k for k, v in self._dwell_state.items() if v["last_seen"] < prune_before]:
                del self._dwell_state[key]
            for key in [k for k, seen in self._alerted_tracks.items() if seen < prune_before]:
                del self._alerted_tracks[key]

        for rule, track_id, dwell_s in triggers:
            self._handle_trigger(
                rule=rule,
                camera_id=camera_id,
                camera_name=camera_name,
                track_id=track_id,
                dwell_s=dwell_s,
                frame=frame,
                all_rules=rules,
                detections=detections,
                trigger_ts=now_ts,
            )

    def _handle_trigger(
        self,
        *,
        rule: dict[str, Any],
        camera_id: int,
        camera_name: str,
        track_id: int,
        dwell_s: float,
        frame: np.ndarray,
        all_rules: list[dict[str, Any]],
        detections: list[dict[str, Any]],
        trigger_ts: float,
    ) -> None:
        ensure_data_dirs()
        triggered_iso = now_ist().isoformat()

        alert = db.create_alert(
            rule_id=int(rule["id"]),
            rule_name=rule["name"],
            camera_id=camera_id,
            camera_name=camera_name,
            track_id=track_id,
            severity=rule["severity"],
            dwell_s=dwell_s,
            triggered_at=triggered_iso,
            clip_status="recording",
        )
        alert_id = int(alert["id"])

        # Save annotated snapshot
        snap_name = f"alert_{alert_id}.jpg"
        snap_path = SNAPSHOTS_DIR / snap_name
        annotated = draw_overlays(
            frame,
            rules=all_rules,
            detections=detections,
            highlight_rule_id=int(rule["id"]),
            highlight_track_id=track_id,
        )
        cv2.putText(
            annotated,
            f"ALERT #{alert_id}: {rule['name']} ({dwell_s:.1f}s)",
            (12, 26),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.65,
            (0, 0, 255),
            2,
            cv2.LINE_AA,
        )
        cv2.imwrite(str(snap_path), annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 90])

        alert = db.update_alert_media(alert_id, snapshot_path=snap_name) or alert
        self._emit("alert", alert)

        # Spawn background evidence clip recorder
        t = threading.Thread(
            target=self._record_clip,
            args=(alert_id, camera_id, trigger_ts),
            name=f"orvix-clip-{alert_id}",
            daemon=True,
        )
        t.start()

    def _record_clip(self, alert_id: int, camera_id: int, trigger_ts: float) -> None:
        try:
            worker = self.stream_manager.get_worker(camera_id)
            if worker is None:
                updated = db.update_alert_media(alert_id, clip_status="failed")
                if updated:
                    self._emit("alert_updated", updated)
                return

            # Wait POST_EVENT_S so the buffer accumulates post-alert footage cleanly
            deadline = time.time() + POST_EVENT_S
            while time.time() < deadline and not self._stop_event.is_set():
                self._stop_event.wait(0.25)

            start_ts = trigger_ts - PRE_EVENT_S
            end_ts = trigger_ts + POST_EVENT_S + 0.5
            frames_data = worker.get_buffer_slice(start_ts, end_ts)

            if not frames_data:
                updated = db.update_alert_media(alert_id, clip_status="failed")
                if updated:
                    self._emit("alert_updated", updated)
                return

            # Subsample to ~10 fps max for compact CPU-friendly clips
            sampled: list[tuple[float, bytes]] = []
            last_kept = 0.0
            for ts, jb in frames_data:
                if ts - last_kept >= 0.095:
                    sampled.append((ts, jb))
                    last_kept = ts
            if not sampled:
                sampled = frames_data

            first_img = cv2.imdecode(np.frombuffer(sampled[0][1], dtype=np.uint8), cv2.IMREAD_COLOR)
            if first_img is None:
                updated = db.update_alert_media(alert_id, clip_status="failed")
                if updated:
                    self._emit("alert_updated", updated)
                return

            h, w = first_img.shape[:2]
            span = max(0.5, sampled[-1][0] - sampled[0][0])
            fps = max(4.0, min(15.0, len(sampled) / span))

            clip_name, ok = self._write_video_clip(alert_id, sampled, w, h, fps)
            if ok:
                updated = db.update_alert_media(alert_id, clip_path=clip_name, clip_status="ready")
            else:
                updated = db.update_alert_media(alert_id, clip_status="failed")

            if updated:
                self._emit("alert_updated", updated)
        except Exception:
            updated = db.update_alert_media(alert_id, clip_status="failed")
            if updated:
                self._emit("alert_updated", updated)

    def _write_video_clip(
        self,
        alert_id: int,
        sampled: list[tuple[float, bytes]],
        width: int,
        height: int,
        fps: float,
    ) -> tuple[str, bool]:
        ensure_data_dirs()
        # Try browser-friendly codecs first (H.264 MP4 / VP8 WebM), then fallback to mp4v / MJPG
        candidates = [
            (f"alert_{alert_id}.mp4", "avc1"),
            (f"alert_{alert_id}.webm", "VP80"),
            (f"alert_{alert_id}.mp4", "mp4v"),
            (f"alert_{alert_id}.avi", "MJPG"),
        ]
        for filename, fourcc_str in candidates:
            out_path: Path = CLIPS_DIR / filename
            fourcc = cv2.VideoWriter_fourcc(*fourcc_str)
            writer = cv2.VideoWriter(str(out_path), fourcc, fps, (width, height))
            if not writer.isOpened():
                writer.release()
                if out_path.exists():
                    out_path.unlink(missing_ok=True)
                continue
            written = 0
            for _, jb in sampled:
                img = cv2.imdecode(np.frombuffer(jb, dtype=np.uint8), cv2.IMREAD_COLOR)
                if img is None:
                    continue
                if img.shape[1] != width or img.shape[0] != height:
                    img = cv2.resize(img, (width, height))
                writer.write(img)
                written += 1
            writer.release()
            if written > 0 and out_path.exists() and out_path.stat().st_size > 0:
                return filename, True
            if out_path.exists():
                out_path.unlink(missing_ok=True)
        return "", False

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.on_alert_event is not None:
            try:
                self.on_alert_event(event_type, payload)
            except Exception:
                pass
