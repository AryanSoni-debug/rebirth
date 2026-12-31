"""AI-based accident scene analysis using OpenCV and Ultralytics YOLO.

Safety & design constraints:
- Object detection alone is NOT proof of an accident.
- Does NOT invent an accident severity score.
- Does NOT determine injuries or medical requirements from an image.
- Does NOT trigger automatic ambulance dispatch.
- If no trained accident-scene classification model is configured, reports
  uncertainty explicitly rather than guessing.
"""

from __future__ import annotations
import os
from functools import lru_cache
from typing import Any

from . import ai_verify

# COCO class names relevant to road/traffic scenes
RELEVANT_CLASSES = {
    "person",
    "bicycle",
    "car",
    "motorcycle",
    "bus",
    "truck",
    "traffic light",
    "fire hydrant",
    "stop sign",
}

SAFETY_DISCLAIMER = (
    "Object detection alone is not proof of an accident. "
    "AI output cannot determine injuries, severity, or medical needs, "
    "and does not trigger automatic ambulance dispatch. "
    "Use manual emergency reporting if needed."
)


def validate_image(data: bytes) -> tuple[bool, str | None, str | None]:
    """Validate image size and format using magic bytes."""
    if not data:
        return False, None, "Empty file."
    if len(data) > ai_verify.MAX_BYTES:
        return False, None, "Image is larger than 5 MB."
    mime = ai_verify.sniff(data)
    if not mime:
        return False, None, "File is not a valid JPG, PNG or WebP image."
    return True, mime, None


def process_with_opencv(data: bytes) -> tuple[Any, dict[str, Any]]:
    """Decode image with OpenCV and compute basic visual quality metrics."""
    import cv2
    import numpy as np

    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("OpenCV could not decode the uploaded image.")

    h, w = img.shape[:2]
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    blur_score = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    brightness = float(gray.mean())
    return img, {
        "width": int(w),
        "height": int(h),
        "blur_variance": round(blur_score, 2),
        "is_blurry": blur_score < 60.0,
        "mean_brightness": round(brightness, 2),
    }


@lru_cache(maxsize=2)
def _load_yolo(model_path: str):
    from ultralytics import YOLO

    return YOLO(model_path)


def _run_yolo_detection(img: Any) -> tuple[list[dict[str, Any]], float | None, str | None]:
    """Run Ultralytics YOLO object detection on an OpenCV BGR image."""
    model_path = os.getenv("YOLO_MODEL_PATH", "yolov8n.pt").strip() or "yolov8n.pt"
    try:
        model = _load_yolo(model_path)
        results = model.predict(source=img, conf=0.25, verbose=False)
    except Exception as exc:
        return [], None, f"YOLO detection unavailable: {exc}"

    detected: list[dict[str, Any]] = []
    if results:
        r0 = results[0]
        names = getattr(r0, "names", {}) or {}
        boxes = getattr(r0, "boxes", None)
        if boxes is not None:
            for box in boxes:
                cls_id = int(box.cls[0]) if hasattr(box, "cls") else -1
                label = str(names.get(cls_id, cls_id))
                if label not in RELEVANT_CLASSES:
                    continue
                conf = float(box.conf[0]) if hasattr(box, "conf") else 0.0
                xyxy = [round(float(v), 1) for v in box.xyxy[0].tolist()] if hasattr(box, "xyxy") else []
                detected.append(
                    {
                        "label": label,
                        "confidence": round(conf, 3),
                        "bbox": xyxy,
                    }
                )

    max_conf = max((o["confidence"] for o in detected), default=None)
    return detected, max_conf, None


def _run_accident_classifier(img: Any) -> dict[str, Any]:
    """Run an optional trained accident-scene classification model if configured."""
    cls_model_path = os.getenv("RESCUENET_ACCIDENT_CLS_MODEL", "").strip()
    if not cls_model_path:
        return {
            "status": "unavailable",
            "label": None,
            "confidence": None,
            "note": (
                "No trained accident-scene classification model is configured "
                "(set RESCUENET_ACCIDENT_CLS_MODEL to enable)."
            ),
        }
    try:
        model = _load_yolo(cls_model_path)
        results = model.predict(source=img, verbose=False)
        if results and getattr(results[0], "probs", None) is not None:
            probs = results[0].probs
            top_idx = int(probs.top1)
            top_conf = float(probs.top1conf)
            names = getattr(results[0], "names", {}) or {}
            label = str(names.get(top_idx, top_idx))
            return {
                "status": "classified" if top_conf >= 0.6 else "uncertain",
                "label": label,
                "confidence": round(top_conf, 3),
                "note": "Model classification is advisory only and not proof of an accident.",
            }
        return {
            "status": "uncertain",
            "label": None,
            "confidence": None,
            "note": "Classifier returned no probability output.",
        }
    except Exception as exc:
        return {
            "status": "unavailable",
            "label": None,
            "confidence": None,
            "note": f"Accident classification model could not run: {exc}",
        }


def analyze_scene(data: bytes) -> dict[str, Any]:
    """Run validation, OpenCV preprocessing, YOLO object detection, and optional scene classification."""
    ok, mime, err = validate_image(data)
    if not ok:
        return {
            "processing_status": "failed",
            "error": err,
            "detected_objects": [],
            "detection_confidence": None,
            "accident_classification": {"status": "unavailable", "label": None, "confidence": None},
            "uncertainty": err,
            "disclaimer": SAFETY_DISCLAIMER,
        }

    try:
        img, cv_metrics = process_with_opencv(data)
    except Exception as exc:
        return {
            "processing_status": "failed",
            "error": str(exc),
            "detected_objects": [],
            "detection_confidence": None,
            "accident_classification": {"status": "unavailable", "label": None, "confidence": None},
            "uncertainty": "Image could not be decoded by OpenCV.",
            "disclaimer": SAFETY_DISCLAIMER,
        }

    detected, max_conf, yolo_err = _run_yolo_detection(img)
    cls_result = _run_accident_classifier(img)

    uncertainty_reasons: list[str] = []
    if cv_metrics["is_blurry"]:
        uncertainty_reasons.append("Image appears blurry, which may reduce detection reliability.")
    if yolo_err:
        uncertainty_reasons.append(yolo_err)
    elif not detected:
        uncertainty_reasons.append("No relevant road-scene objects (vehicles/persons) were detected.")
    if cls_result["status"] in ("unavailable", "uncertain"):
        uncertainty_reasons.append(cls_result["note"])

    processing_status = "partial" if yolo_err else "completed"

    return {
        "processing_status": processing_status,
        "mime": mime,
        "opencv_metrics": cv_metrics,
        "detected_objects": detected,
        "detection_confidence": max_conf,
        "accident_classification": cls_result,
        "uncertainty": " ".join(uncertainty_reasons) if uncertainty_reasons else None,
        "disclaimer": SAFETY_DISCLAIMER,
    }
