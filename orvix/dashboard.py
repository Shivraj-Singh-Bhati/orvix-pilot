"""Sprint 4: Auth, RBAC, REST API, WebSocket live feed, and MJPEG streaming."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from orvix import db
from orvix.config import (
    CLIPS_DIR,
    COOLDOWN_S,
    IGNORE_SCHEDULE,
    SESSION_COOKIE_NAME,
    SESSION_TTL_S,
    SNAPSHOTS_DIR,
    now_ist,
)
from orvix.detection import DetectionManager
from orvix.rules import RuleEngine, draw_overlays, is_in_schedule
from orvix.security import create_session_token, verify_password, verify_session_token
from orvix.streams import StreamManager

HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class WSConnectionManager:
    """Thread-safe WebSocket connection registry and broadcaster."""

    def __init__(self) -> None:
        self._connections: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._connections.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._connections.discard(ws)

    async def broadcast(self, event: str, data: Any) -> None:
        message = json.dumps({"event": event, "data": data})
        async with self._lock:
            targets = list(self._connections)
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_text(message)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._connections.discard(ws)

    def broadcast_from_thread(self, event: str, data: Any) -> None:
        if self._loop is None or self._loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(self.broadcast(event, data), self._loop)


class RuntimeServices:
    def __init__(self) -> None:
        self.ws_manager = WSConnectionManager()
        self.stream_manager = StreamManager()
        self.rule_engine = RuleEngine(
            stream_manager=self.stream_manager,
            on_alert_event=self.ws_manager.broadcast_from_thread,
        )
        self.detection_manager = DetectionManager(
            stream_manager=self.stream_manager,
            rule_engine=self.rule_engine,
        )


def get_services(request: Request) -> RuntimeServices:
    return request.app.state.services  # type: ignore[no-any-return]


def get_current_user(request: Request) -> dict[str, Any]:
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    payload = verify_session_token(token)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return {
        "id": payload["uid"],
        "username": payload["sub"],
        "role": payload["role"],
    }


def require_roles(*allowed_roles: str):
    def _dep(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        if user["role"] not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires role: {', '.join(allowed_roles)}",
            )
        return user

    return _dep


# --- Request schemas ---

class LoginRequest(BaseModel):
    username: str
    password: str


class CameraCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    location: str = Field(default="", max_length=120)
    url: str = Field(..., min_length=1, max_length=1000)
    ai_fps: int = Field(default=5, ge=1, le=10)
    enabled: bool = True


class CameraUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    location: str | None = Field(default=None, max_length=120)
    url: str | None = Field(default=None, min_length=1, max_length=1000)
    ai_fps: int | None = Field(default=None, ge=1, le=10)
    enabled: bool | None = None


class RuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    camera_id: int
    zone: list[list[float]] = Field(..., min_length=3)
    start_time: str
    end_time: str
    min_dwell_s: float = Field(default=3.0, ge=0.0, le=3600.0)
    severity: str = Field(default="high")
    enabled: bool = True


class RuleUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    camera_id: int | None = None
    zone: list[list[float]] | None = Field(default=None, min_length=3)
    start_time: str | None = None
    end_time: str | None = None
    min_dwell_s: float | None = Field(default=None, ge=0.0, le=3600.0)
    severity: str | None = None
    enabled: bool | None = None


class AlertUpdateRequest(BaseModel):
    status: str
    notes: str | None = None


class IssueCreateRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=160)
    description: str = Field(default="", max_length=2000)
    category: str = Field(default="suspicious_activity")
    severity: str = Field(default="medium")
    camera_id: int | None = None
    alert_id: int | None = None
    attach_snapshot: bool = True


class IssueUpdateRequest(BaseModel):
    status: str
    resolution_notes: str | None = Field(default=None, max_length=2000)


def _validate_rule_fields(
    *,
    zone: list[list[float]] | None,
    start_time: str | None,
    end_time: str | None,
    severity: str | None,
) -> None:
    if zone is not None:
        if len(zone) < 3:
            raise HTTPException(status_code=400, detail="Zone polygon must have at least 3 points")
        for pt in zone:
            if len(pt) != 2 or not (0.0 <= float(pt[0]) <= 1.0 and 0.0 <= float(pt[1]) <= 1.0):
                raise HTTPException(
                    status_code=400, detail="Zone points must be normalised [x, y] in [0, 1]"
                )
    if start_time is not None and not HHMM_RE.match(start_time.strip()):
        raise HTTPException(status_code=400, detail="start_time must be HH:MM (24h)")
    if end_time is not None and not HHMM_RE.match(end_time.strip()):
        raise HTTPException(status_code=400, detail="end_time must be HH:MM (24h)")
    if severity is not None and severity.strip().lower() not in {"low", "medium", "high"}:
        raise HTTPException(status_code=400, detail="severity must be low, medium, or high")


def _placeholder_jpeg(text: str) -> bytes:
    img = np.zeros((360, 640, 3), dtype=np.uint8)
    img[:] = (22, 27, 34)
    cv2.putText(img, text, (32, 185), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (160, 175, 195), 2, cv2.LINE_AA)
    ok, enc = cv2.imencode(".jpg", img)
    return enc.tobytes() if ok else b""


def build_health_payload(services: RuntimeServices) -> dict[str, Any]:
    cameras = services.stream_manager.list_health()
    for cam in cameras:
        dets, _, infer_ms = services.detection_manager.get_detections(int(cam["camera_id"]))
        cam["people_count"] = sum(1 for d in dets if int(d["class_id"]) == 0)
        cam["total_detections"] = len(dets)
        cam["inference_ms"] = round(infer_ms, 1)

    alerts = db.list_alerts(limit=500)
    counts = {"new": 0, "acknowledged": 0, "resolved": 0, "total": len(alerts)}
    for a in alerts:
        st = a["status"]
        if st in counts:
            counts[st] += 1

    issues = db.list_issues(limit=500)
    issue_counts = {"open": 0, "in_progress": 0, "resolved": 0, "total": len(issues)}
    for iss in issues:
        st = iss["status"]
        if st in issue_counts:
            issue_counts[st] += 1

    return {
        "app": "ORVIX — Campus CCTV Alerting · Pilot",
        "ist_now": now_ist().isoformat(),
        "ignore_schedule": IGNORE_SCHEDULE,
        "cooldown_s": COOLDOWN_S,
        "cameras": cameras,
        "alert_counts": counts,
        "issue_counts": issue_counts,
    }


def register_routes(app: FastAPI) -> None:
    router = APIRouter()

    # --- Auth ---

    @router.post("/api/auth/login")
    def login(body: LoginRequest, response: Response) -> dict[str, Any]:
        user = db.get_user_by_username(body.username.strip())
        if user is None or not verify_password(body.password, user["password_hash"]):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

        token = create_session_token(int(user["id"]), user["username"], user["role"])
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_S,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"id": user["id"], "username": user["username"], "role": user["role"]}

    @router.post("/api/auth/logout")
    def logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    @router.get("/api/auth/me")
    def auth_me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return user

    # --- System Health / Status ---

    @router.get("/api/status")
    def system_status(
        user: dict[str, Any] = Depends(get_current_user),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        payload = build_health_payload(services)
        payload["user"] = user
        return payload

    # --- Cameras ---

    @router.get("/api/cameras")
    def list_cameras(
        user: dict[str, Any] = Depends(get_current_user),
        services: RuntimeServices = Depends(get_services),
    ) -> list[dict[str, Any]]:
        return build_health_payload(services)["cameras"]

    @router.post("/api/cameras", status_code=201)
    def create_camera(
        body: CameraCreateRequest,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        cam = db.create_camera(
            name=body.name,
            location=body.location,
            url=body.url,
            ai_fps=body.ai_fps,
            enabled=body.enabled,
        )
        services.stream_manager.sync_from_db()
        services.detection_manager.sync_from_db()
        return cam

    @router.patch("/api/cameras/{camera_id}")
    def update_camera(
        camera_id: int,
        body: CameraUpdateRequest,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        cam = db.update_camera(
            camera_id,
            name=body.name,
            location=body.location,
            url=body.url,
            ai_fps=body.ai_fps,
            enabled=body.enabled,
        )
        if cam is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        services.stream_manager.sync_from_db()
        services.detection_manager.sync_from_db()
        return cam

    @router.delete("/api/cameras/{camera_id}")
    def delete_camera(
        camera_id: int,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, bool]:
        ok = db.delete_camera(camera_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Camera not found")
        services.stream_manager.sync_from_db()
        services.detection_manager.sync_from_db()
        services.rule_engine.reload_rules()
        return {"ok": True}

    @router.get("/api/cameras/{camera_id}/snapshot")
    def camera_snapshot(
        camera_id: int,
        overlay: bool = Query(default=False),
        user: dict[str, Any] = Depends(get_current_user),
        services: RuntimeServices = Depends(get_services),
    ) -> Response:
        worker = services.stream_manager.get_worker(camera_id)
        if worker is None:
            return Response(content=_placeholder_jpeg("Camera disabled or offline"), media_type="image/jpeg")

        frame, jpeg_bytes, _ = worker.get_latest_frame()
        if frame is None:
            return Response(content=_placeholder_jpeg(f"Connecting: {worker.name}..."), media_type="image/jpeg")

        if overlay:
            rules = [r for r in db.list_rules(camera_id) if r["enabled"]]
            dets, _, _ = services.detection_manager.get_detections(camera_id)
            annotated = draw_overlays(frame, rules=rules, detections=dets)
            ok, enc = cv2.imencode(".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
            if ok:
                jpeg_bytes = enc.tobytes()

        if not jpeg_bytes:
            jpeg_bytes = _placeholder_jpeg("Frame unavailable")
        return Response(content=jpeg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @router.get("/api/cameras/{camera_id}/stream")
    async def camera_mjpeg_stream(
        camera_id: int,
        overlay: bool = Query(default=True),
        user: dict[str, Any] = Depends(get_current_user),
        services: RuntimeServices = Depends(get_services),
    ) -> StreamingResponse:
        if db.get_camera(camera_id) is None:
            raise HTTPException(status_code=404, detail="Camera not found")

        async def frame_generator():
            placeholder = _placeholder_jpeg("Waiting for camera stream...")
            while True:
                worker = services.stream_manager.get_worker(camera_id)
                jpg = placeholder
                if worker is not None:
                    frame, raw_jpg, _ = worker.get_latest_frame()
                    if frame is not None:
                        if overlay:
                            rules = [r for r in db.list_rules(camera_id) if r["enabled"]]
                            dets, _, infer_ms = services.detection_manager.get_detections(camera_id)
                            annotated = draw_overlays(frame, rules=rules, detections=dets)
                            health = worker.get_health()
                            hud = f"{worker.name} | {health['measured_fps']} FPS | AI {infer_ms:.0f}ms"
                            cv2.putText(
                                annotated,
                                hud,
                                (10, 22),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.55,
                                (240, 246, 252),
                                2,
                                cv2.LINE_AA,
                            )
                            ok, enc = cv2.imencode(
                                ".jpg", annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 78]
                            )
                            if ok:
                                jpg = enc.tobytes()
                        elif raw_jpg:
                            jpg = raw_jpg
                    else:
                        health = worker.get_health()
                        jpg = _placeholder_jpeg(f"{worker.name}: {health['status']}...")
                else:
                    jpg = _placeholder_jpeg("Camera disabled")

                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                    + jpg
                    + b"\r\n"
                )
                await asyncio.sleep(0.1)

        return StreamingResponse(
            frame_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    # --- Rules ---

    @router.get("/api/rules")
    def list_rules(
        camera_id: int | None = None,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> list[dict[str, Any]]:
        rules = db.list_rules(camera_id=camera_id)
        now_dt = now_ist()
        for r in rules:
            r["in_schedule"] = is_in_schedule(r["start_time"], r["end_time"], now_dt)
        return rules

    @router.post("/api/rules", status_code=201)
    def create_rule(
        body: RuleCreateRequest,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        if db.get_camera(body.camera_id) is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        _validate_rule_fields(
            zone=body.zone,
            start_time=body.start_time,
            end_time=body.end_time,
            severity=body.severity,
        )
        rule = db.create_rule(
            name=body.name,
            camera_id=body.camera_id,
            zone=[[round(float(x), 4), round(float(y), 4)] for x, y in body.zone],
            start_time=body.start_time,
            end_time=body.end_time,
            min_dwell_s=body.min_dwell_s,
            severity=body.severity,
            enabled=body.enabled,
        )
        rule["in_schedule"] = is_in_schedule(rule["start_time"], rule["end_time"], now_ist())
        services.rule_engine.reload_rules()
        return rule

    @router.patch("/api/rules/{rule_id}")
    def update_rule(
        rule_id: int,
        body: RuleUpdateRequest,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        if body.camera_id is not None and db.get_camera(body.camera_id) is None:
            raise HTTPException(status_code=404, detail="Camera not found")
        _validate_rule_fields(
            zone=body.zone,
            start_time=body.start_time,
            end_time=body.end_time,
            severity=body.severity,
        )
        norm_zone = (
            [[round(float(x), 4), round(float(y), 4)] for x, y in body.zone]
            if body.zone is not None
            else None
        )
        rule = db.update_rule(
            rule_id,
            name=body.name,
            camera_id=body.camera_id,
            zone=norm_zone,
            start_time=body.start_time,
            end_time=body.end_time,
            min_dwell_s=body.min_dwell_s,
            severity=body.severity,
            enabled=body.enabled,
        )
        if rule is None:
            raise HTTPException(status_code=404, detail="Rule not found")
        rule["in_schedule"] = is_in_schedule(rule["start_time"], rule["end_time"], now_ist())
        services.rule_engine.reload_rules()
        return rule

    @router.delete("/api/rules/{rule_id}")
    def delete_rule(
        rule_id: int,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, bool]:
        ok = db.delete_rule(rule_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Rule not found")
        services.rule_engine.reload_rules()
        return {"ok": True}

    # --- Alerts ---

    @router.get("/api/alerts")
    def list_alerts(
        status_filter: str | None = Query(default=None, alias="status"),
        severity: str | None = None,
        camera_id: int | None = None,
        limit: int = Query(default=100, ge=1, le=500),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> list[dict[str, Any]]:
        return db.list_alerts(
            status=status_filter,
            severity=severity,
            camera_id=camera_id,
            limit=limit,
        )

    @router.get("/api/alerts/{alert_id}")
    def get_alert(
        alert_id: int,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        alert = db.get_alert(alert_id)
        if alert is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        return alert

    @router.patch("/api/alerts/{alert_id}")
    def update_alert(
        alert_id: int,
        body: AlertUpdateRequest,
        user: dict[str, Any] = Depends(require_roles("admin", "operator")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        target_status = body.status.strip().lower()
        if target_status not in {"new", "acknowledged", "resolved"}:
            raise HTTPException(status_code=400, detail="status must be new, acknowledged, or resolved")
        alert = db.update_alert_status(
            alert_id,
            status=target_status,
            actor=user["username"],
            notes=body.notes,
        )
        if alert is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        services.ws_manager.broadcast_from_thread("alert_updated", alert)
        return alert

    @router.get("/api/alerts/{alert_id}/snapshot")
    def get_alert_snapshot(
        alert_id: int,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> FileResponse:
        alert = db.get_alert(alert_id)
        if alert is None or not alert["snapshot_path"]:
            raise HTTPException(status_code=404, detail="Snapshot not found")
        path = (SNAPSHOTS_DIR / Path(alert["snapshot_path"]).name).resolve()
        if not path.exists():
            raise HTTPException(status_code=404, detail="Snapshot file missing")
        return FileResponse(str(path), media_type="image/jpeg")

    @router.get("/api/alerts/{alert_id}/clip")
    def get_alert_clip(
        alert_id: int,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> FileResponse:
        alert = db.get_alert(alert_id)
        if alert is None or not alert["clip_path"]:
            raise HTTPException(status_code=404, detail="Clip not ready")
        path = (CLIPS_DIR / Path(alert["clip_path"]).name).resolve()
        if not path.exists():
            raise HTTPException(status_code=404, detail="Clip file missing")
        ext = path.suffix.lower()
        media_type = {
            ".webm": "video/webm",
            ".mp4": "video/mp4",
            ".avi": "video/x-msvideo",
        }.get(ext, "application/octet-stream")
        return FileResponse(str(path), media_type=media_type, filename=path.name)

    # --- Issues (Viewer reports, Admin resolves) ---

    @router.get("/api/issues")
    def list_issues(
        status_filter: str | None = Query(default=None, alias="status"),
        limit: int = Query(default=200, ge=1, le=500),
        user: dict[str, Any] = Depends(get_current_user),
    ) -> list[dict[str, Any]]:
        return db.list_issues(status=status_filter, limit=limit)

    @router.post("/api/issues", status_code=201)
    def create_issue(
        body: IssueCreateRequest,
        user: dict[str, Any] = Depends(get_current_user),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        allowed_categories = {
            "suspicious_activity",
            "trespass",
            "camera_offline",
            "obstruction",
            "false_positive",
            "other",
        }
        category = body.category.strip().lower()
        if category not in allowed_categories:
            raise HTTPException(status_code=400, detail="Invalid issue category")
        severity = body.severity.strip().lower()
        if severity not in {"low", "medium", "high"}:
            raise HTTPException(status_code=400, detail="severity must be low, medium, or high")

        camera_name = ""
        if body.camera_id is not None:
            cam = db.get_camera(body.camera_id)
            if cam is None:
                raise HTTPException(status_code=404, detail="Camera not found")
            camera_name = cam["name"]

        if body.alert_id is not None and db.get_alert(body.alert_id) is None:
            raise HTTPException(status_code=404, detail="Alert not found")

        issue = db.create_issue(
            title=body.title,
            description=body.description,
            category=category,
            severity=severity,
            camera_id=body.camera_id,
            camera_name=camera_name,
            alert_id=body.alert_id,
            created_by=user["username"],
            created_role=user["role"],
        )

        if body.attach_snapshot and body.camera_id is not None:
            worker = services.stream_manager.get_worker(body.camera_id)
            if worker is not None:
                frame, _, _ = worker.get_latest_frame()
                if frame is not None:
                    rules = [r for r in db.list_rules(body.camera_id) if r["enabled"]]
                    dets, _, _ = services.detection_manager.get_detections(body.camera_id)
                    annotated = draw_overlays(frame, rules=rules, detections=dets)
                    snap_name = f"issue_{issue['id']}.jpg"
                    SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                    snap_path = SNAPSHOTS_DIR / snap_name
                    if cv2.imwrite(str(snap_path), annotated, [int(cv2.IMWRITE_JPEG_QUALITY), 88]):
                        issue = db.update_issue_snapshot(int(issue["id"]), snap_name) or issue

        services.ws_manager.broadcast_from_thread("issue", issue)
        return issue

    @router.patch("/api/issues/{issue_id}")
    def update_issue(
        issue_id: int,
        body: IssueUpdateRequest,
        user: dict[str, Any] = Depends(require_roles("admin")),
        services: RuntimeServices = Depends(get_services),
    ) -> dict[str, Any]:
        target_status = body.status.strip().lower()
        if target_status not in {"open", "in_progress", "resolved"}:
            raise HTTPException(status_code=400, detail="status must be open, in_progress, or resolved")
        issue = db.update_issue_status(
            issue_id,
            status=target_status,
            actor=user["username"],
            resolution_notes=body.resolution_notes,
        )
        if issue is None:
            raise HTTPException(status_code=404, detail="Issue not found")
        services.ws_manager.broadcast_from_thread("issue_updated", issue)
        return issue

    @router.get("/api/issues/{issue_id}/snapshot")
    def get_issue_snapshot(
        issue_id: int,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> FileResponse:
        issue = db.get_issue(issue_id)
        if issue is None or not issue["snapshot_path"]:
            raise HTTPException(status_code=404, detail="Snapshot not found")
        path = (SNAPSHOTS_DIR / Path(issue["snapshot_path"]).name).resolve()
        if not path.exists():
            raise HTTPException(status_code=404, detail="Snapshot file missing")
        return FileResponse(str(path), media_type="image/jpeg")

    # --- WebSocket ---

    @router.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        token = websocket.cookies.get(SESSION_COOKIE_NAME, "")
        payload = verify_session_token(token)
        if payload is None:
            await websocket.close(code=4401)
            return

        services: RuntimeServices = websocket.app.state.services
        await services.ws_manager.connect(websocket)
        try:
            await websocket.send_text(
                json.dumps({"event": "health", "data": build_health_payload(services)})
            )
            while True:
                # Keep connection alive; ignore client pings or echo
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            await services.ws_manager.disconnect(websocket)

    app.include_router(router)
