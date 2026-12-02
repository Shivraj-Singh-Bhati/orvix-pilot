"""Sprint 2: Per-camera YOLOv8n + ByteTrack detection workers."""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from ultralytics import YOLO

from orvix import db
from orvix.config import MODEL_PATH
from orvix.streams import StreamManager

if TYPE_CHECKING:
    from orvix.rules import RuleEngine

TARGET_CLASSES = [0, 2, 3, 5, 7]
CONF_THRESHOLD = 0.35


class DetectionWorker:
    """Runs an isolated YOLO('data/yolov8n.pt') + ByteTrack instance for one camera."""

    def __init__(
        self,
        camera_id: int,
        stream_manager: StreamManager,
        rule_engine: RuleEngine,
    ) -> None:
        self.camera_id = camera_id
        self.stream_manager = stream_manager
        self.rule_engine = rule_engine

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._latest_detections: list[dict[str, Any]] = []
        self._latest_ts: float = 0.0
        self._inference_ms: float = 0.0
        self._model: YOLO | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"orvix-detect-{self.camera_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def get_latest(self) -> tuple[list[dict[str, Any]], float, float]:
        with self._lock:
            return list(self._latest_detections), self._latest_ts, self._inference_ms

    def _run(self) -> None:
        # One dedicated model instance per camera so ByteTrack track IDs never mix
        model_path = str(MODEL_PATH)
        while not self._stop_event.is_set():
            if not MODEL_PATH.exists():
                self._stop_event.wait(2.0)
                continue
            try:
                self._model = YOLO(model_path)
                break
            except Exception:
                self._stop_event.wait(2.0)

        if self._model is None or self._stop_event.is_set():
            return

        last_processed_frame_ts = 0.0

        while not self._stop_event.is_set():
            worker = self.stream_manager.get_worker(self.camera_id)
            if worker is None:
                self._stop_event.wait(0.5)
                continue

            ai_fps = max(1, min(10, int(worker.ai_fps)))
            interval = 1.0 / float(ai_fps)
            tick_start = time.monotonic()

            frame, _, frame_ts = worker.get_latest_frame()
            if frame is None or frame_ts <= last_processed_frame_ts:
                self._stop_event.wait(0.05)
                continue

            last_processed_frame_ts = frame_ts
            t0 = time.monotonic()

            try:
                results = self._model.track(
                    frame,
                    persist=True,
                    tracker="bytetrack.yaml",
                    classes=TARGET_CLASSES,
                    conf=CONF_THRESHOLD,
                    verbose=False,
                )
            except Exception:
                self._stop_event.wait(0.2)
                continue

            infer_ms = (time.monotonic() - t0) * 1000.0
            detections: list[dict[str, Any]] = []

            if results:
                res = results[0]
                names = res.names or {}
                boxes = res.boxes
                if boxes is not None and len(boxes) > 0:
                    xyxyn = boxes.xyxyn.cpu().tolist()
                    confs = boxes.conf.cpu().tolist()
                    clss = boxes.cls.cpu().tolist()
                    ids = (
                        boxes.id.int().cpu().tolist()
                        if boxes.id is not None
                        else [-1] * len(xyxyn)
                    )
                    for box, conf, cls_id, track_id in zip(xyxyn, confs, clss, ids):
                        cid = int(cls_id)
                        detections.append(
                            {
                                "track_id": int(track_id),
                                "class_id": cid,
                                "class_name": str(names.get(cid, str(cid))),
                                "conf": round(float(conf), 3),
                                "box": [round(float(v), 4) for v in box],
                            }
                        )

            now_ts = time.time()
            with self._lock:
                self._latest_detections = detections
                self._latest_ts = now_ts
                self._inference_ms = infer_ms

            self.rule_engine.evaluate(
                camera_id=self.camera_id,
                camera_name=worker.name,
                frame=frame,
                detections=detections,
                now_ts=now_ts,
            )

            elapsed = time.monotonic() - tick_start
            sleep_for = interval - elapsed
            if sleep_for > 0:
                self._stop_event.wait(sleep_for)


class DetectionManager:
    """Manages per-camera DetectionWorker threads."""

    def __init__(self, stream_manager: StreamManager, rule_engine: RuleEngine) -> None:
        self.stream_manager = stream_manager
        self.rule_engine = rule_engine
        self._lock = threading.RLock()
        self._workers: dict[int, DetectionWorker] = {}

    def start(self) -> None:
        self.sync_from_db()

    def stop(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.stop()

    def sync_from_db(self) -> None:
        cameras = db.list_cameras(include_encrypted=False)
        enabled_ids = {int(c["id"]) for c in cameras if c["enabled"]}

        with self._lock:
            for cam_id in list(self._workers.keys()):
                if cam_id not in enabled_ids:
                    worker = self._workers.pop(cam_id)
                    worker.stop()

            for cam_id in enabled_ids:
                if cam_id not in self._workers:
                    worker = DetectionWorker(cam_id, self.stream_manager, self.rule_engine)
                    self._workers[cam_id] = worker
                    worker.start()

    def get_detections(self, camera_id: int) -> tuple[list[dict[str, Any]], float, float]:
        with self._lock:
            worker = self._workers.get(camera_id)
        if worker is None:
            return [], 0.0, 0.0
        return worker.get_latest()
