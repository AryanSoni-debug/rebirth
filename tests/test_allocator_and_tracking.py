"""Tests for smart ambulance/hospital recommendation, dispatcher approval, audit log, and live tracking."""

from __future__ import annotations
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from backend import allocator, db_models, maps_service, security as sec, tracking


class AllocatorAndTrackingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self._orig_db = sec.DB_PATH
        sec.DB_PATH = sec.Path(self._tmp.name)
        sec.init_db()
        db_models.init_tables()

    def tearDown(self):
        sec.DB_PATH = self._orig_db
        try:
            os.unlink(self._tmp.name)
        except OSError:
            pass

    def test_hospital_filtering_excludes_unconfirmed_and_outdated(self):
        now = int(time.time())
        hospitals = [
            {
                "id": "H1",
                "name": "Confirmed ICU",
                "availability_status": "confirmed",
                "available_beds": 5,
                "emergency_available": 1,
                "icu_beds": 2,
                "ventilators": 1,
                "updated_at": now,
            },
            {
                "id": "H2",
                "name": "Outdated Hospital",
                "availability_status": "outdated",
                "available_beds": 10,
                "emergency_available": 1,
                "icu_beds": 4,
                "ventilators": 2,
                "updated_at": now - 99999,
            },
            {
                "id": "H3",
                "name": "No ICU",
                "availability_status": "confirmed",
                "available_beds": 5,
                "emergency_available": 1,
                "icu_beds": 0,
                "ventilators": 1,
                "updated_at": now,
            },
        ]
        suitable, excluded = allocator.filter_suitable_hospitals(
            hospitals, need_icu=True, need_emergency=True, need_ventilator=True
        )
        self.assertEqual([h["id"] for h in suitable], ["H1"])
        self.assertEqual(len(excluded), 2)

    def test_recommend_and_dispatcher_approval_with_audit(self):
        def fake_matrix(origins, destinations):
            res = {}
            for i in range(len(origins)):
                for j in range(len(destinations)):
                    res[(i, j)] = {
                        "distance_meters": 2000 + i * 500 + j * 300,
                        "distance_km": 2.0,
                        "duration_seconds": 180 + i * 60 + j * 45,
                        "duration_min": 3 + i + j,
                    }
            return res

        with patch.object(maps_service, "compute_route_matrix", side_effect=fake_matrix):
            rec = allocator.recommend_allocation(
                incident_id="INC-1001",
                lat=21.205,
                lon=81.33,
                requested_by="user@example.com",
                need_icu=True,
                need_ventilator=True,
            )

        self.assertEqual(rec["status"], "pending_approval")
        self.assertTrue(rec["requires_dispatcher_approval"])
        alloc_id = rec["allocation_id"]
        amb_id = rec["recommended"]["ambulance_id"]

        # Approve by admin/dispatcher
        dec = allocator.decide_allocation(
            allocation_id=alloc_id,
            dispatcher_email="aniiketpathak@gmail.com",
            approve=True,
            note="Verified and approved",
        )
        self.assertEqual(dec["status"], "approved")

        # Ambulance should now be Assigned (not in available_only list)
        avail_ids = [a["id"] for a in db_models.list_ambulances(available_only=True)]
        self.assertNotIn(amb_id, avail_ids)

        # Audit log should have both 'recommended' and 'approved_dispatch'
        audit = allocator.list_audit_log()
        actions = [a["action"] for a in audit]
        self.assertIn("recommended", actions)
        self.assertIn("approved_dispatch", actions)

    def test_tracking_authorization_and_stale_gps(self):
        self.assertFalse(tracking.is_authorized_ambulance_personnel({"role": "user"}, None))
        self.assertTrue(tracking.is_authorized_ambulance_personnel({"role": "admin"}, None))
        with patch.dict("os.environ", {"AMBULANCE_DEVICE_TOKEN": "secret-amb-1"}):
            self.assertTrue(tracking.is_authorized_ambulance_personnel(None, "secret-amb-1"))
            self.assertFalse(tracking.is_authorized_ambulance_personnel(None, "wrong-token"))

        upd = tracking.update_ambulance_location(
            ambulance_id="AMB-101",
            lat=21.210,
            lon=81.340,
            recorded_by="ambulance-device",
            status="Ambulance on the way",
            eta_min=5,
        )
        self.assertFalse(upd["gps_stale"])

        fresh = tracking.get_tracking_snapshot("AMB-101", now_ts=upd["recorded_at"] + 10)
        self.assertFalse(fresh["gps_stale"])
        self.assertEqual(len(fresh["trail"]), 1)

        stale = tracking.get_tracking_snapshot("AMB-101", now_ts=upd["recorded_at"] + 500)
        self.assertTrue(stale["gps_stale"])


if __name__ == "__main__":
    unittest.main()
