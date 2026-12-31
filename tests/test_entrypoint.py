"""Test für entrypoint.sh (Docker): Argumente erreichen yt-upload."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "entrypoint.sh"


@pytest.mark.parametrize(("args", "expected"), [
    ([], "yt-upload -D"),
    (["-v"], "yt-upload -v"),
    (["-a"], "yt-upload -a"),
    (["--version"], "yt-upload --version"),
    (["echo", "hallo"], "hallo"),
])
def test_arguments(tmp_path, args, expected):
    fake = tmp_path / "yt-upload"
    fake.write_text('#!/bin/sh\necho "yt-upload $*"\n')
    fake.chmod(0o755)
    script = tmp_path / "entrypoint.sh"
    script.write_text(SCRIPT.read_text(encoding="utf-8")
                      .replace("/usr/local/bin/yt-upload", str(fake))
                      .replace("/app/yt-upload", str(tmp_path / "fehlt")), encoding="utf-8")
    result = subprocess.run(["sh", str(script), *args], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == expected
