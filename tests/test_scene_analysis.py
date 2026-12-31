"""Tests for AI-based accident scene analysis (OpenCV + YOLO)."""

from __future__ import annotations
import io
import unittest
from unittest.mock import patch

from PIL import Image

from backend import ai_verify, scene_analysis, security as sec


def _make_jpeg_bytes(width: int = 160, height: int = 120) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(120, 140, 160)).save(buf, format="JPEG")
    return buf.getvalue()


class SceneAnalysisTests(unittest.TestCase):
    def test_rejects_empty_and_invalid_image(self):
        res_empty = scene_analysis.analyze_scene(b"")
        self.assertEqual(res_empty["processing_status"], "failed")

        res_bad = scene_analysis.analyze_scene(b"not-an-image")
        self.assertEqual(res_bad["processing_status"], "failed")
        self.assertIn("valid JPG, PNG or WebP", res_bad["error"])

    def test_opencv_and_yolo_structured_output_without_severity_or_dispatch(self):
        jpg = _make_jpeg_bytes()
        fake_objects = [
            {"label": "car", "confidence": 0.88, "bbox": [10.0, 20.0, 100.0, 90.0]},
            {"label": "person", "confidence": 0.74, "bbox": [110.0, 30.0, 140.0, 100.0]},
        ]
        with patch.object(
            scene_analysis, "_run_yolo_detection", return_value=(fake_objects, 0.88, None)
        ):
            res = scene_analysis.analyze_scene(jpg)

        self.assertEqual(res["processing_status"], "completed")
        self.assertEqual(res["opencv_metrics"]["width"], 160)
        self.assertEqual(res["opencv_metrics"]["height"], 120)
        self.assertEqual(len(res["detected_objects"]), 2)
        self.assertEqual(res["detection_confidence"], 0.88)
        self.assertEqual(res["accident_classification"]["status"], "unavailable")
        self.assertIn("not proof of an accident", res["disclaimer"].lower())
        self.assertIsNotNone(res["uncertainty"])
        # Ensure forbidden fields are never invented
        self.assertNotIn("severity", res)
        self.assertNotIn("severity_score", res)
        self.assertNotIn("injuries", res)
        self.assertNotIn("auto_dispatch", res)

    def test_verify_rejects_selfie_with_no_vehicle(self):
        jpg = _make_jpeg_bytes()
        fake_sa = {
            "processing_status": "completed",
            "detected_objects": [{"label": "person", "confidence": 0.92, "bbox": [10, 10, 100, 100]}],
        }
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "", "HF_TOKEN": ""}, clear=False):
            with patch.object(scene_analysis, "analyze_scene", return_value=fake_sa):
                with sec.connect() as c:
                    res = ai_verify.verify(jpg, "image/jpeg", c, "test@example.com", "RN-TEST", 21.2, 81.3)
        self.assertEqual(res["verdict"], "rejected")
        codes = [s["code"] for s in res["signals"]]
        self.assertIn("no_vehicle_selfie", codes)


if __name__ == "__main__":
    unittest.main()
