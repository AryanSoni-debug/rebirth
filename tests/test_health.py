"""Basic smoke tests for RescueNet backend."""

from backend import main


def test_frontend_dir_exists():
    assert main.FRONTEND_DIR.exists()
    assert (main.FRONTEND_DIR / "index.html").exists()


def test_health_endpoint():
    assert main.health() == {"status": "ok", "service": "RescueNet API"}
