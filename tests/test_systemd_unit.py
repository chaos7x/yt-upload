"""Prüft Einstellungen der systemd-Unit, von denen das Verhalten des Codes abhängt."""

from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "debian" / "yt-upload.service"


def test_stop_does_not_kill_running_ffmpeg():
    assert "KillMode=mixed" in UNIT.read_text(encoding="utf-8").splitlines()
