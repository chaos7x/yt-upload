"""Tests für das init.d-Skript mit echtem start-stop-daemon (Pfade auf tmp_path umgebogen)."""

import getpass
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "debian" / "init.d" / "yt-upload"

pytestmark = pytest.mark.skipif(not shutil.which("start-stop-daemon"), reason="start-stop-daemon fehlt")


@pytest.fixture
def service(tmp_path):
    started = tmp_path / "started"
    daemon = tmp_path / "yt-upload"
    daemon.write_text(
        f"#!{sys.executable}\nimport os, time\n"
        f"with open({str(started)!r}, 'a') as f:\n    f.write(f'{{os.getpid()}}\\n')\ntime.sleep(60)\n"
    )
    daemon.chmod(0o755)
    lsb = tmp_path / "lsb"
    lsb.write_text("log_daemon_msg() { :; }\nlog_end_msg() { return $1; }\n")
    user = getpass.getuser()
    text = SCRIPT.read_text(encoding="utf-8")
    for old, new in {
        "DAEMON=/usr/bin/yt-upload": f"DAEMON={daemon}",
        "PIDFILE=/run/$NAME.pid": f"PIDFILE={tmp_path}/pid",
        '"/run/$NAME"': f'"{tmp_path}/run"',
        "RUN_AS=yt-upload": f"RUN_AS={user}",
        "$RUN_AS:$RUN_AS": f"{user}:{os.getgid()}",
        '-g "$RUN_AS"': f"-g {os.getgid()}",
        "/lib/lsb/init-functions": str(lsb),
    }.items():
        assert old in text
        text = text.replace(old, new)
    script = tmp_path / "init"
    script.write_text(text, encoding="utf-8")

    def pids(expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = started.read_text().split() if started.exists() else []
            if len(found) >= expected:
                break
            time.sleep(0.05)
        return [int(p) for p in found]

    def run(action):
        return subprocess.run(["sh", str(script), action], check=False, timeout=30).returncode

    yield run, pids
    for pid in pids(0):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_second_start_does_not_start_a_second_daemon(service):
    run, pids = service
    assert run("start") == 0
    assert len(pids(1)) == 1
    assert run("start") == 0
    time.sleep(0.5)
    assert len(pids(1)) == 1
    assert run("stop") == 0
    # Beendet (als Zombie ohne init im Container ggf. noch in der Prozessliste)
    stat = Path(f"/proc/{pids(1)[0]}/stat")
    assert not stat.exists() or ") Z " in stat.read_text()


def test_restart_starts_a_stopped_service(service):
    run, pids = service
    assert run("restart") == 0
    assert len(pids(1)) == 1
