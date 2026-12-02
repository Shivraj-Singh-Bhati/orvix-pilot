"""Thread-safe SQLite database layer with single lock and pilot seed data."""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from orvix.config import DB_PATH, SAMPLE_VIDEO_PATH, ensure_data_dirs, now_ist
from orvix.security import encrypt_url, hash_password, mask_url

_DB_LOCK = threading.RLock()


def _connect() -> sqlite3.Connection:
    ensure_data_dirs()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def init_db() -> None:
    """Create schema if missing and insert seed data on first run."""
    with _DB_LOCK:
        with _connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'operator', 'viewer')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cameras (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    location TEXT NOT NULL DEFAULT '',
                    url_enc TEXT NOT NULL,
                    url_hint TEXT NOT NULL DEFAULT '',
                    ai_fps INTEGER NOT NULL DEFAULT 5 CHECK(ai_fps BETWEEN 1 AND 10),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
                    zone_json TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    min_dwell_s REAL NOT NULL DEFAULT 3.0,
                    severity TEXT NOT NULL DEFAULT 'high' CHECK(severity IN ('low', 'medium', 'high')),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id INTEGER REFERENCES rules(id) ON DELETE SET NULL,
                    rule_name TEXT NOT NULL,
                    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL,
                    camera_name TEXT NOT NULL,
                    track_id INTEGER NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new', 'acknowledged', 'resolved')),
                    dwell_s REAL NOT NULL,
                    triggered_at TEXT NOT NULL,
                    snapshot_path TEXT NOT NULL DEFAULT '',
                    clip_path TEXT NOT NULL DEFAULT '',
                    clip_status TEXT NOT NULL DEFAULT 'recording',
                    ack_by TEXT NOT NULL DEFAULT '',
                    ack_at TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS issues (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'suspicious_activity',
                    severity TEXT NOT NULL DEFAULT 'medium' CHECK(severity IN ('low', 'medium', 'high')),
                    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'in_progress', 'resolved')),
                    camera_id INTEGER REFERENCES cameras(id) ON DELETE SET NULL,
                    camera_name TEXT NOT NULL DEFAULT '',
                    alert_id INTEGER REFERENCES alerts(id) ON DELETE SET NULL,
                    snapshot_path TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL,
                    created_role TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    resolved_by TEXT NOT NULL DEFAULT '',
                    resolved_at TEXT NOT NULL DEFAULT '',
                    resolution_notes TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_alerts_triggered_at ON alerts(triggered_at DESC);
                CREATE INDEX IF NOT EXISTS idx_rules_camera_id ON rules(camera_id);
                CREATE INDEX IF NOT EXISTS idx_issues_created_at ON issues(created_at DESC);
                """
            )

            now_str = now_ist().isoformat()

            user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            if user_count == 0:
                seed_users = [
                    ("admin", hash_password("admin123"), "admin", now_str),
                    ("operator", hash_password("operator123"), "operator", now_str),
                    ("viewer", hash_password("viewer123"), "viewer", now_str),
                ]
                conn.executemany(
                    "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                    seed_users,
                )

            cam_count = conn.execute("SELECT COUNT(*) FROM cameras").fetchone()[0]
            if cam_count == 0:
                sample_url = str(SAMPLE_VIDEO_PATH)
                cur = conn.execute(
                    """
                    INSERT INTO cameras (name, location, url_enc, url_hint, ai_fps, enabled, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "Main Walkway (Demo)",
                        "North Courtyard",
                        encrypt_url(sample_url),
                        mask_url(sample_url),
                        5,
                        1,
                        now_str,
                    ),
                )
                cam_id = cur.lastrowid

                rule_count = conn.execute("SELECT COUNT(*) FROM rules").fetchone()[0]
                if rule_count == 0 and cam_id is not None:
                    # Default courtyard walkway polygon covering main pedestrian path in vtest.avi
                    default_zone = [[0.15, 0.25], [0.90, 0.25], [0.92, 0.92], [0.12, 0.92]]
                    conn.execute(
                        """
                        INSERT INTO rules (
                            name, camera_id, zone_json, start_time, end_time,
                            min_dwell_s, severity, enabled, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "After-Hours Courtyard Trespass",
                            cam_id,
                            json.dumps(default_zone),
                            "22:00",
                            "06:00",
                            2.0,
                            "high",
                            1,
                            now_str,
                        ),
                    )
            conn.commit()


# --- Users ---

def get_user_by_username(username: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        with _connect() as conn:
            row = conn.execute(
                "SELECT id, username, password_hash, role, created_at FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            return _row_to_dict(row)


def list_users() -> list[dict[str, Any]]:
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(
                "SELECT id, username, role, created_at FROM users ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]


# --- Cameras ---

def list_cameras(include_encrypted: bool = False) -> list[dict[str, Any]]:
    cols = (
        "id, name, location, url_enc, url_hint, ai_fps, enabled, created_at"
        if include_encrypted
        else "id, name, location, url_hint, ai_fps, enabled, created_at"
    )
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(f"SELECT {cols} FROM cameras ORDER BY id ASC").fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                result.append(d)
            return result


def get_camera(camera_id: int, include_encrypted: bool = False) -> dict[str, Any] | None:
    cols = (
        "id, name, location, url_enc, url_hint, ai_fps, enabled, created_at"
        if include_encrypted
        else "id, name, location, url_hint, ai_fps, enabled, created_at"
    )
    with _DB_LOCK:
        with _connect() as conn:
            row = conn.execute(f"SELECT {cols} FROM cameras WHERE id = ?", (camera_id,)).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["enabled"] = bool(d["enabled"])
            return d


def create_camera(name: str, url: str, ai_fps: int = 5, enabled: bool = True, location: str = "") -> dict[str, Any]:
    now_str = now_ist().isoformat()
    ai_fps = max(1, min(10, int(ai_fps)))
    url_enc = encrypt_url(url.strip())
    hint = mask_url(url.strip())
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO cameras (name, location, url_enc, url_hint, ai_fps, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (name.strip(), location.strip(), url_enc, hint, ai_fps, 1 if enabled else 0, now_str),
            )
            conn.commit()
            cam_id = cur.lastrowid
    return get_camera(int(cam_id), include_encrypted=False)  # type: ignore[return-value]


def update_camera(
    camera_id: int,
    *,
    name: str | None = None,
    location: str | None = None,
    url: str | None = None,
    ai_fps: int | None = None,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    fields: list[str] = []
    params: list[Any] = []
    if name is not None:
        fields.append("name = ?")
        params.append(name.strip())
    if location is not None:
        fields.append("location = ?")
        params.append(location.strip())
    if url is not None and url.strip():
        fields.append("url_enc = ?")
        params.append(encrypt_url(url.strip()))
        fields.append("url_hint = ?")
        params.append(mask_url(url.strip()))
    if ai_fps is not None:
        fields.append("ai_fps = ?")
        params.append(max(1, min(10, int(ai_fps))))
    if enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if enabled else 0)

    if not fields:
        return get_camera(camera_id, include_encrypted=False)

    params.append(camera_id)
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(f"UPDATE cameras SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_camera(camera_id, include_encrypted=False)


def delete_camera(camera_id: int) -> bool:
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
            conn.commit()
            return cur.rowcount > 0


# --- Rules ---

def _hydrate_rule(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["zone"] = json.loads(d.pop("zone_json"))
    d["enabled"] = bool(d["enabled"])
    return d


def list_rules(camera_id: int | None = None) -> list[dict[str, Any]]:
    with _DB_LOCK:
        with _connect() as conn:
            if camera_id is not None:
                rows = conn.execute(
                    """
                    SELECT r.*, c.name AS camera_name
                    FROM rules r
                    JOIN cameras c ON c.id = r.camera_id
                    WHERE r.camera_id = ?
                    ORDER BY r.id ASC
                    """,
                    (camera_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.*, c.name AS camera_name
                    FROM rules r
                    JOIN cameras c ON c.id = r.camera_id
                    ORDER BY r.id ASC
                    """
                ).fetchall()
            return [_hydrate_rule(r) for r in rows]


def get_rule(rule_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        with _connect() as conn:
            row = conn.execute(
                """
                SELECT r.*, c.name AS camera_name
                FROM rules r
                JOIN cameras c ON c.id = r.camera_id
                WHERE r.id = ?
                """,
                (rule_id,),
            ).fetchone()
            return _hydrate_rule(row) if row is not None else None


def create_rule(
    name: str,
    camera_id: int,
    zone: list[list[float]],
    start_time: str,
    end_time: str,
    min_dwell_s: float = 3.0,
    severity: str = "high",
    enabled: bool = True,
) -> dict[str, Any]:
    now_str = now_ist().isoformat()
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO rules (
                    name, camera_id, zone_json, start_time, end_time,
                    min_dwell_s, severity, enabled, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    int(camera_id),
                    json.dumps(zone),
                    start_time.strip(),
                    end_time.strip(),
                    float(min_dwell_s),
                    severity.strip().lower(),
                    1 if enabled else 0,
                    now_str,
                ),
            )
            conn.commit()
            rule_id = cur.lastrowid
    return get_rule(int(rule_id))  # type: ignore[return-value]


def update_rule(
    rule_id: int,
    *,
    name: str | None = None,
    camera_id: int | None = None,
    zone: list[list[float]] | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    min_dwell_s: float | None = None,
    severity: str | None = None,
    enabled: bool | None = None,
) -> dict[str, Any] | None:
    fields: list[str] = []
    params: list[Any] = []
    if name is not None:
        fields.append("name = ?")
        params.append(name.strip())
    if camera_id is not None:
        fields.append("camera_id = ?")
        params.append(int(camera_id))
    if zone is not None:
        fields.append("zone_json = ?")
        params.append(json.dumps(zone))
    if start_time is not None:
        fields.append("start_time = ?")
        params.append(start_time.strip())
    if end_time is not None:
        fields.append("end_time = ?")
        params.append(end_time.strip())
    if min_dwell_s is not None:
        fields.append("min_dwell_s = ?")
        params.append(float(min_dwell_s))
    if severity is not None:
        fields.append("severity = ?")
        params.append(severity.strip().lower())
    if enabled is not None:
        fields.append("enabled = ?")
        params.append(1 if enabled else 0)

    if not fields:
        return get_rule(rule_id)

    params.append(rule_id)
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(f"UPDATE rules SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_rule(rule_id)


def delete_rule(rule_id: int) -> bool:
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            conn.commit()
            return cur.rowcount > 0


# --- Alerts ---

def create_alert(
    *,
    rule_id: int,
    rule_name: str,
    camera_id: int,
    camera_name: str,
    track_id: int,
    severity: str,
    dwell_s: float,
    triggered_at: str,
    snapshot_path: str = "",
    clip_path: str = "",
    clip_status: str = "recording",
) -> dict[str, Any]:
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO alerts (
                    rule_id, rule_name, camera_id, camera_name, track_id,
                    severity, status, dwell_s, triggered_at,
                    snapshot_path, clip_path, clip_status
                )
                VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    rule_name,
                    camera_id,
                    camera_name,
                    track_id,
                    severity,
                    round(float(dwell_s), 2),
                    triggered_at,
                    snapshot_path,
                    clip_path,
                    clip_status,
                ),
            )
            conn.commit()
            alert_id = cur.lastrowid
    return get_alert(int(alert_id))  # type: ignore[return-value]


def get_alert(alert_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        with _connect() as conn:
            row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
            return _row_to_dict(row)


def list_alerts(
    *,
    status: str | None = None,
    severity: str | None = None,
    camera_id: int | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if severity:
        clauses.append("severity = ?")
        params.append(severity)
    if camera_id is not None:
        clauses.append("camera_id = ?")
        params.append(camera_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(500, int(limit))))
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM alerts {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]


def update_alert_media(
    alert_id: int,
    *,
    snapshot_path: str | None = None,
    clip_path: str | None = None,
    clip_status: str | None = None,
) -> dict[str, Any] | None:
    fields: list[str] = []
    params: list[Any] = []
    if snapshot_path is not None:
        fields.append("snapshot_path = ?")
        params.append(snapshot_path)
    if clip_path is not None:
        fields.append("clip_path = ?")
        params.append(clip_path)
    if clip_status is not None:
        fields.append("clip_status = ?")
        params.append(clip_status)
    if not fields:
        return get_alert(alert_id)
    params.append(alert_id)
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(f"UPDATE alerts SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_alert(alert_id)


def update_alert_status(
    alert_id: int,
    *,
    status: str,
    actor: str,
    notes: str | None = None,
) -> dict[str, Any] | None:
    now_str = now_ist().isoformat()
    fields = ["status = ?", "ack_by = ?", "ack_at = ?"]
    params: list[Any] = [status, actor, now_str]
    if notes is not None:
        fields.append("notes = ?")
        params.append(notes)
    params.append(alert_id)
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(f"UPDATE alerts SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_alert(alert_id)


# --- Issues ---

def create_issue(
    *,
    title: str,
    description: str,
    category: str,
    severity: str,
    camera_id: int | None,
    camera_name: str,
    alert_id: int | None,
    created_by: str,
    created_role: str,
) -> dict[str, Any]:
    now_str = now_ist().isoformat()
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO issues (
                    title, description, category, severity, status,
                    camera_id, camera_name, alert_id,
                    created_by, created_role, created_at
                )
                VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
                """,
                (
                    title.strip(),
                    description.strip(),
                    category.strip().lower(),
                    severity.strip().lower(),
                    camera_id,
                    camera_name,
                    alert_id,
                    created_by,
                    created_role,
                    now_str,
                ),
            )
            conn.commit()
            issue_id = cur.lastrowid
    return get_issue(int(issue_id))  # type: ignore[return-value]


def get_issue(issue_id: int) -> dict[str, Any] | None:
    with _DB_LOCK:
        with _connect() as conn:
            row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
            return _row_to_dict(row)


def list_issues(
    *,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(500, int(limit))))
    with _DB_LOCK:
        with _connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM issues {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]


def update_issue_snapshot(issue_id: int, snapshot_path: str) -> dict[str, Any] | None:
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(
                "UPDATE issues SET snapshot_path = ? WHERE id = ?",
                (snapshot_path, issue_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_issue(issue_id)


def update_issue_status(
    issue_id: int,
    *,
    status: str,
    actor: str,
    resolution_notes: str | None = None,
) -> dict[str, Any] | None:
    now_str = now_ist().isoformat()
    fields = ["status = ?"]
    params: list[Any] = [status]
    if status == "resolved":
        fields.extend(["resolved_by = ?", "resolved_at = ?"])
        params.extend([actor, now_str])
    elif status == "in_progress":
        fields.extend(["resolved_by = ?", "resolved_at = ?"])
        params.extend([actor, ""])
    else:
        fields.extend(["resolved_by = ?", "resolved_at = ?"])
        params.extend(["", ""])
    if resolution_notes is not None:
        fields.append("resolution_notes = ?")
        params.append(resolution_notes.strip())
    params.append(issue_id)
    with _DB_LOCK:
        with _connect() as conn:
            cur = conn.execute(f"UPDATE issues SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
            if cur.rowcount == 0:
                return None
    return get_issue(issue_id)
