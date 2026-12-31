"""Tests for Google Maps Platform integration, ambulance DB retrieval, and route comparison."""

from __future__ import annotations
import unittest
from unittest.mock import patch

from backend import db_models, main, maps_service


class MapsTests(unittest.TestCase):
    def test_db_ambulances_seeded_and_retrieved(self):
        ambs = db_models.list_ambulances(available_only=True)
        self.assertGreaterEqual(len(ambs), 5)
        self.assertEqual(ambs[0]["id"], "AMB-101")
        self.assertIn("lat", ambs[0])
        self.assertIn("lon", ambs[0])

    def test_decode_polyline(self):
        # Standard Google polyline example: "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
        pts = maps_service.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
        self.assertEqual(len(pts), 3)
        self.assertAlmostEqual(pts[0][0], 38.5, places=4)
        self.assertAlmostEqual(pts[0][1], -120.2, places=4)

    def test_missing_api_key_uses_free_osrm_without_straight_line_fallback(self):
        fake_osrm = {
            "code": "Ok",
            "routes": [
                {
                    "distance": 3200.0,
                    "duration": 300.0,
                    "geometry": {"coordinates": [[81.3, 21.2], [81.35, 21.25]]},
                }
            ],
        }
        with patch.dict("os.environ", {"GOOGLE_MAPS_API_KEY": ""}, clear=False):
            with patch.object(maps_service, "_get_json", return_value=fake_osrm):
                res = maps_service.compute_route(21.2, 81.3, 21.25, 81.35)
            self.assertEqual(res["provider"], "osrm-free")
            self.assertEqual(res["duration_min"], 5)
            self.assertEqual(res["distance_km"], 3.2)

    def test_compare_ambulance_hospital_options_mocked(self):
        fake_ambs = [
            {"id": "AMB-101", "type": "ALS", "lat": 21.19, "lon": 81.28},
            {"id": "AMB-102", "type": "BLS", "lat": 21.21, "lon": 81.36},
        ]
        fake_hosps = [
            {"place_id": "p1", "name": "Hospital A", "lat": 21.22, "lon": 81.37},
            {"place_id": "p2", "name": "Hospital B", "lat": 21.25, "lon": 81.40},
        ]

        def fake_post(url, payload, field_mask, timeout=15):
            if "computeRouteMatrix" in url:
                origins = payload["origins"]
                dests = payload["destinations"]
                # Return matrix elements for either amb->acc (2x1) or acc->hosp (1x2)
                if len(origins) == 2 and len(dests) == 1:
                    return [
                        {"originIndex": 0, "destinationIndex": 0, "condition": "ROUTE_EXISTS", "distanceMeters": 5000, "duration": "420s"},
                        {"originIndex": 1, "destinationIndex": 0, "condition": "ROUTE_EXISTS", "distanceMeters": 2400, "duration": "180s"},
                    ]
                return [
                    {"originIndex": 0, "destinationIndex": 0, "condition": "ROUTE_EXISTS", "distanceMeters": 3000, "duration": "240s"},
                    {"originIndex": 0, "destinationIndex": 1, "condition": "ROUTE_EXISTS", "distanceMeters": 7000, "duration": "540s"},
                ]
            if "computeRoutes" in url:
                return {
                    "routes": [
                        {
                            "distanceMeters": 2400,
                            "duration": "180s",
                            "polyline": {"encodedPolyline": "_p~iF~ps|U_ulLnnqC"},
                        }
                    ]
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.dict("os.environ", {"GOOGLE_MAPS_API_KEY": "test-key"}, clear=False):
            with patch.object(maps_service, "_post_json", side_effect=fake_post):
                res = maps_service.compare_ambulance_hospital_options(
                    21.205, 81.33, fake_ambs, fake_hosps
                )
        self.assertEqual(res["recommended"]["ambulance"]["id"], "AMB-102")
        self.assertEqual(res["recommended"]["hospital"]["name"], "Hospital A")
        self.assertEqual(res["combinations"][0]["total_eta_min"], 7)
        self.assertGreaterEqual(len(res["recommended"]["route_to_scene"]["polyline"]), 2)

    def test_route_validation_rejects_out_of_range_coords(self):
        with self.assertRaises(Exception):
            main.RouteBody(origin_lat=120.0, origin_lon=81.3, dest_lat=21.2, dest_lon=81.35)


if __name__ == "__main__":
    unittest.main()
