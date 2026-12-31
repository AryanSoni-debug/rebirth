"""Live ambulance tracking service with WebSocket broadcast and stale-GPS detection."""

from __future__ import annotations
import os
import time
from typing import Any

from fastapi import WebSocket

from . import db_models, security as sec

STALE_GPS_SEC = 120  # Mark GPS as stale if no update in 2 minutes

EMERGENCY_STATUSES = (
    "Emergency reported",
    "Awaiting verification",
    "Ambulance assigned",
    "Ambulance on the way",
    "Arrived at accident location",
    "Patient transported",
    "Completed",
)


class TrackingHub:
    """In-memory WebSocket connection manager for live tracking broadcasts."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for ws in list(self._clients):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


hub = TrackingHub()


def is_authorized_ambulance_personnel(user: dict[str, Any] | None, device_token: str | None) -> bool:
    """Allow admins or holders of the configured AMBULANCE_DEVICE_TOKEN."""
    if user and user.get("role") == "admin":
        return True
    expected = os.getenv("AMBULANCE_DEVICE_TOKEN", "").strip()
    if expected and device_token and device_token.strip() == expected:
        return True
    return False


def update_ambulance_location(
    ambulance_id: str,
    lat: float,
    lon: float,
    recorded_by: str,
    request_id: str | None = None,
    status: str | None = None,
    eta_min: int | None = None,
) -> dict[str, Any]:
    """Persist GPS update for an ambulance and optional emergency request status."""
    db_models.init_tables()
    now = int(time.time())
    if status and status not in EMERGENCY_STATUSES:
        raise ValueError(f"Invalid emergency status: {status}")

    with sec.connect() as c:
        amb = c.execute("SELECT id, status FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
        if not amb:
            raise LookupError(f"Ambulance {ambulance_id} not found.")

        c.execute(
            "UPDATE ambulances SET lat = ?, lon = ?, updated_at = ? WHERE id = ?",
            (lat, lon, now, ambulance_id),
        )
        if request_id:
            req = c.execute("SELECT id FROM emergency_requests WHERE id = ?", (request_id,)).fetchone()
            if req:
                c.execute(
                    "UPDATE emergency_requests SET status = COALESCE(?, status), "
                    "ambulance_id = ?, eta_min = COALESCE(?, eta_min), updated_at = ? WHERE id = ?",
                    (status, ambulance_id, eta_min, now, request_id),
                )
        c.execute(
            "INSERT INTO ambulance_tracking (ambulance_id, request_id, lat, lon, eta_min, status, recorded_by, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ambulance_id, request_id, lat, lon, eta_min, status or amb["status"], recorded_by, now),
        )

    return {
        "ambulance_id": ambulance_id,
        "request_id": request_id,
        "lat": lat,
        "lon": lon,
        "eta_min": eta_min,
        "status": status or "Location updated",
        "recorded_at": now,
        "gps_stale": False,
    }


def get_tracking_snapshot(ambulance_id: str, now_ts: int | None = None) -> dict[str, Any]:
    """Return latest ambulance GPS, stale-GPS flag, and recent trail."""
    db_models.init_tables()
    now = now_ts if now_ts is not None else int(time.time())
    with sec.connect() as c:
        amb = c.execute(
            "SELECT id, type, lat, lon, status, base_name, updated_at FROM ambulances WHERE id = ?",
            (ambulance_id,),
        ).fetchone()
        if not amb:
            raise LookupError(f"Ambulance {ambulance_id} not found.")
        trail = c.execute(
            "SELECT lat, lon, eta_min, status, recorded_at FROM ambulance_tracking "
            "WHERE ambulance_id = ? ORDER BY id DESC LIMIT 20",
            (ambulance_id,),
        ).fetchall()

    age_sec = max(0, now - int(amb["updated_at"]))
    return {
        "ambulance": dict(amb),
        "gps_age_seconds": age_sec,
        "gps_stale": age_sec > STALE_GPS_SEC,
        "trail": [dict(r) for r in trail],
    }
