"""Smart ambulance and hospital recommendation service.

Key safeguards:
- Uses verified hospital database availability (never assumes beds from Google Maps).
- Marks unconfirmed, offline, or outdated hospital records clearly.
- Never allocates an ambulance that is already occupied (status != 'Available').
- Requires explicit dispatcher approval before actual dispatch.
- Records an audit trail for every recommendation and approval/rejection decision.
"""

from __future__ import annotations
import time
from typing import Any

from . import db_models, maps_service, security as sec


def filter_suitable_hospitals(
    hospitals: list[dict[str, Any]],
    need_icu: bool = False,
    need_emergency: bool = True,
    need_ventilator: bool = False,
    min_beds: int = 1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter hospitals with confirmed, up-to-date availability matching requirements."""
    suitable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for h in hospitals:
        reasons: list[str] = []
        if h.get("availability_status") != "confirmed":
            reasons.append(f"availability is {h.get('availability_status', 'unconfirmed')}")
        if int(h.get("available_beds", 0)) < min_beds:
            reasons.append("insufficient available beds")
        if need_emergency and not int(h.get("emergency_available", 0)):
            reasons.append("emergency department unavailable")
        if need_icu and int(h.get("icu_beds", 0)) < 1:
            reasons.append("no ICU beds available")
        if need_ventilator and int(h.get("ventilators", 0)) < 1:
            reasons.append("no ventilators available")

        if reasons:
            excluded.append({**h, "exclusion_reasons": reasons})
        else:
            suitable.append(h)

    return suitable, excluded


def recommend_allocation(
    incident_id: str,
    lat: float,
    lon: float,
    requested_by: str,
    need_icu: bool = False,
    need_emergency: bool = True,
    need_ventilator: bool = False,
    min_beds: int = 1,
) -> dict[str, Any]:
    """Compute ranked ambulance + hospital recommendations (pending dispatcher approval)."""
    ambulances = db_models.list_ambulances(available_only=True)
    if not ambulances:
        raise maps_service.MapsServiceError("No available (unoccupied) ambulances in database.", status_code=404)

    all_hospitals = db_models.list_hospitals()
    suitable_hospitals, excluded_hospitals = filter_suitable_hospitals(
        all_hospitals,
        need_icu=need_icu,
        need_emergency=need_emergency,
        need_ventilator=need_ventilator,
        min_beds=min_beds,
    )
    if not suitable_hospitals:
        raise maps_service.MapsServiceError(
            "No hospitals with confirmed, up-to-date availability match the reported requirements.",
            status_code=404,
        )

    acc_pt = [{"lat": lat, "lon": lon}]
    amb_matrix = maps_service.compute_route_matrix(ambulances, acc_pt)
    hosp_matrix = maps_service.compute_route_matrix(acc_pt, suitable_hospitals)

    ranked_ambs: list[dict[str, Any]] = []
    for idx, amb in enumerate(ambulances):
        leg = amb_matrix.get((idx, 0))
        if leg:
            ranked_ambs.append({**amb, **leg})
    ranked_ambs.sort(key=lambda a: (a["duration_seconds"], a["distance_meters"]))

    ranked_hosps: list[dict[str, Any]] = []
    for idx, h in enumerate(suitable_hospitals):
        leg = hosp_matrix.get((0, idx))
        if leg:
            ranked_hosps.append({**h, **leg})
    ranked_hosps.sort(key=lambda h: (h["duration_seconds"], -int(h["available_beds"])))

    if not ranked_ambs or not ranked_hosps:
        raise maps_service.MapsServiceError(
            "Could not calculate road travel times for available ambulances/hospitals.",
            status_code=502,
        )

    options: list[dict[str, Any]] = []
    for amb in ranked_ambs[:3]:
        for hosp in ranked_hosps[:3]:
            total_s = amb["duration_seconds"] + hosp["duration_seconds"]
            options.append(
                {
                    "ambulance_id": amb["id"],
                    "ambulance_type": amb["type"],
                    "amb_eta_min": amb["duration_min"],
                    "amb_distance_km": amb["distance_km"],
                    "hospital_id": hosp["id"],
                    "hospital_name": hosp["name"],
                    "hosp_eta_min": hosp["duration_min"],
                    "hosp_distance_km": hosp["distance_km"],
                    "total_eta_min": max(1, (total_s + 59) // 60),
                    "total_duration_seconds": total_s,
                    "icu_beds": hosp["icu_beds"],
                    "available_beds": hosp["available_beds"],
                    "ventilators": hosp["ventilators"],
                }
            )
    options.sort(key=lambda o: (o["total_duration_seconds"], -o["available_beds"]))

    best = options[0]
    reason = (
        f"{best['ambulance_id']} ({best['amb_eta_min']} min road ETA) → "
        f"{best['hospital_name']} ({best['hosp_eta_min']} min road ETA, "
        f"{best['available_beds']} beds, {best['icu_beds']} ICU, {best['ventilators']} ventilators)."
    )

    now = int(time.time())
    with sec.connect() as c:
        cur = c.execute(
            """
            INSERT INTO allocations (
                incident_id, ambulance_id, hospital_id, amb_eta_min, hosp_eta_min,
                total_eta_min, status, reason, requested_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending_approval', ?, ?, ?)
            """,
            (
                incident_id,
                best["ambulance_id"],
                best["hospital_id"],
                best["amb_eta_min"],
                best["hosp_eta_min"],
                best["total_eta_min"],
                reason,
                requested_by,
                now,
            ),
        )
        alloc_id = cur.lastrowid
        c.execute(
            "INSERT INTO allocation_audit_log (allocation_id, action, actor_email, note, created_at) "
            "VALUES (?, 'recommended', ?, ?, ?)",
            (alloc_id, requested_by, reason, now),
        )

    return {
        "allocation_id": alloc_id,
        "status": "pending_approval",
        "requires_dispatcher_approval": True,
        "recommended": best,
        "alternatives": options[1:5],
        "excluded_hospitals": [
            {"id": h["id"], "name": h["name"], "reasons": h["exclusion_reasons"]}
            for h in excluded_hospitals
        ],
    }


def decide_allocation(
    allocation_id: int, dispatcher_email: str, approve: bool, note: str = ""
) -> dict[str, Any]:
    """Approve or reject a pending allocation; atomically reserves ambulance and hospital bed on approval."""
    now = int(time.time())
    with sec.connect() as c:
        alloc = c.execute(
            "SELECT * FROM allocations WHERE id = ?", (allocation_id,)
        ).fetchone()
        if not alloc:
            raise maps_service.MapsServiceError("Allocation not found.", status_code=404)
        if alloc["status"] != "pending_approval":
            raise maps_service.MapsServiceError(
                f"Allocation is already {alloc['status']}.", status_code=409
            )

        if not approve:
            c.execute(
                "UPDATE allocations SET status='rejected', approved_by=?, decided_at=? WHERE id=?",
                (dispatcher_email, now, allocation_id),
            )
            c.execute(
                "INSERT INTO allocation_audit_log (allocation_id, action, actor_email, note, created_at) "
                "VALUES (?, 'rejected', ?, ?, ?)",
                (allocation_id, dispatcher_email, note or "Rejected by dispatcher", now),
            )
            return {"allocation_id": allocation_id, "status": "rejected"}

        # Atomic check: ensure ambulance is still Available (not occupied) and hospital has beds
        amb = c.execute(
            "SELECT status FROM ambulances WHERE id = ?", (alloc["ambulance_id"],)
        ).fetchone()
        if not amb or amb["status"] != "Available":
            raise maps_service.MapsServiceError(
                f"Ambulance {alloc['ambulance_id']} is no longer available.", status_code=409
            )
        hosp = c.execute(
            "SELECT available_beds, is_online, availability_confirmed FROM hospitals WHERE id = ?",
            (alloc["hospital_id"],),
        ).fetchone()
        if not hosp or not hosp["is_online"] or not hosp["availability_confirmed"] or hosp["available_beds"] < 1:
            raise maps_service.MapsServiceError(
                f"Hospital {alloc['hospital_id']} no longer has confirmed available beds.",
                status_code=409,
            )

        c.execute(
            "UPDATE ambulances SET status='Assigned', updated_at=? WHERE id=?",
            (now, alloc["ambulance_id"]),
        )
        c.execute(
            "UPDATE hospitals SET available_beds = available_beds - 1, updated_at=? WHERE id=?",
            (now, alloc["hospital_id"]),
        )
        c.execute(
            "UPDATE allocations SET status='approved', approved_by=?, decided_at=? WHERE id=?",
            (dispatcher_email, now, allocation_id),
        )
        c.execute(
            "INSERT INTO allocation_audit_log (allocation_id, action, actor_email, note, created_at) "
            "VALUES (?, 'approved_dispatch', ?, ?, ?)",
            (allocation_id, dispatcher_email, note or "Approved for dispatch", now),
        )
        return {
            "allocation_id": allocation_id,
            "status": "approved",
            "ambulance_id": alloc["ambulance_id"],
            "hospital_id": alloc["hospital_id"],
        }


def list_audit_log(limit: int = 50) -> list[dict[str, Any]]:
    """Return recent allocation audit records."""
    db_models.init_tables()
    with sec.connect() as c:
        rows = c.execute(
            "SELECT id, allocation_id, action, actor_email, note, created_at "
            "FROM allocation_audit_log ORDER BY id DESC LIMIT ?",
            (max(1, min(200, limit)),),
        ).fetchall()
    return [dict(r) for r in rows]
