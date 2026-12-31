"""SQLite tables and helpers for emergency resources (ambulances, hospitals, allocations, audit)."""

from __future__ import annotations
import time
from . import security as sec

STALE_AVAILABILITY_SEC = 6 * 3600  # 6 hours

DEFAULT_AMBULANCES = [
    ("AMB-101", "ALS", 21.1904, 81.2849, "Available", "Durg District Hospital"),
    ("AMB-102", "BLS", 21.2092, 81.3651, "Available", "Sector 9 Hospital Bhilai"),
    ("AMB-103", "ALS", 21.2167, 81.3792, "Available", "Apollo BSR Bhilai"),
    ("AMB-104", "BLS", 21.1830, 81.3180, "Available", "Pulgaon Chowk Unit"),
    ("AMB-105", "ALS", 21.2350, 81.3450, "Available", "Supela / Nehru Nagar Unit"),
]

DEFAULT_HOSPITALS = [
    ("HOSP-01", "Durg District Hospital", 21.1904, 81.2849, 1, 1, 6, 24, 1, 4),
    ("HOSP-02", "JLN Hospital & Research Centre (Sector 9)", 21.2092, 81.3651, 1, 1, 12, 40, 1, 8),
    ("HOSP-03", "Apollo BSR Hospital Bhilai", 21.2167, 81.3792, 1, 1, 8, 18, 1, 6),
    ("HOSP-04", "BM Shah Hospital Bhilai", 21.2240, 81.3510, 1, 1, 4, 14, 1, 2),
]


def init_tables() -> None:
    """Create emergency resource tables if missing and seed initial rows once."""
    now = int(time.time())
    with sec.connect() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS ambulances (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL CHECK(type IN ('BLS', 'ALS', 'ICU')),
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'Available',
                base_name TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS hospitals (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                is_online INTEGER NOT NULL DEFAULT 1,
                availability_confirmed INTEGER NOT NULL DEFAULT 1,
                icu_beds INTEGER NOT NULL DEFAULT 0,
                available_beds INTEGER NOT NULL DEFAULT 0,
                emergency_available INTEGER NOT NULL DEFAULT 1,
                ventilators INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS allocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                incident_id TEXT NOT NULL,
                ambulance_id TEXT NOT NULL,
                hospital_id TEXT NOT NULL,
                amb_eta_min INTEGER NOT NULL,
                hosp_eta_min INTEGER NOT NULL,
                total_eta_min INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending_approval', 'approved', 'rejected')),
                reason TEXT NOT NULL,
                requested_by TEXT NOT NULL,
                approved_by TEXT,
                created_at INTEGER NOT NULL,
                decided_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS allocation_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                allocation_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                actor_email TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS emergency_requests (
                id TEXT PRIMARY KEY,
                reporter_email TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'Emergency reported',
                ambulance_id TEXT,
                hospital_id TEXT,
                eta_min INTEGER,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ambulance_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ambulance_id TEXT NOT NULL,
                request_id TEXT,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                eta_min INTEGER,
                status TEXT NOT NULL,
                recorded_by TEXT NOT NULL,
                recorded_at INTEGER NOT NULL
            );
            """
        )
        if not c.execute("SELECT 1 FROM ambulances LIMIT 1").fetchone():
            for amb_id, amb_type, lat, lon, status, base in DEFAULT_AMBULANCES:
                c.execute(
                    "INSERT INTO ambulances (id, type, lat, lon, status, base_name, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (amb_id, amb_type, lat, lon, status, base, now),
                )
        if not c.execute("SELECT 1 FROM hospitals LIMIT 1").fetchone():
            for hid, name, lat, lon, on, conf, icu, beds, er, vent in DEFAULT_HOSPITALS:
                c.execute(
                    "INSERT INTO hospitals (id, name, lat, lon, is_online, availability_confirmed, "
                    "icu_beds, available_beds, emergency_available, ventilators, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (hid, name, lat, lon, on, conf, icu, beds, er, vent, now),
                )


def list_ambulances(available_only: bool = False) -> list[dict]:
    """Retrieve ambulance locations from the SQLite database."""
    init_tables()
    with sec.connect() as c:
        sql = (
            "SELECT id, type, lat, lon, status, base_name, updated_at FROM ambulances "
            + ("WHERE status = 'Available' " if available_only else "")
            + "ORDER BY id"
        )
        rows = c.execute(sql).fetchall()
    return [dict(r) for r in rows]


def list_hospitals(now_ts: int | None = None) -> list[dict]:
    """Retrieve verified hospital records and flag unconfirmed/outdated availability."""
    init_tables()
    now = now_ts if now_ts is not None else int(time.time())
    with sec.connect() as c:
        rows = c.execute(
            "SELECT id, name, lat, lon, is_online, availability_confirmed, "
            "icu_beds, available_beds, emergency_available, ventilators, updated_at "
            "FROM hospitals ORDER BY id"
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        is_stale = (now - int(d["updated_at"])) > STALE_AVAILABILITY_SEC
        if not d["is_online"]:
            d["availability_status"] = "offline"
        elif not d["availability_confirmed"]:
            d["availability_status"] = "unconfirmed"
        elif is_stale:
            d["availability_status"] = "outdated"
        else:
            d["availability_status"] = "confirmed"
        out.append(d)
    return out
