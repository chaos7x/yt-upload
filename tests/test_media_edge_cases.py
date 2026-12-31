"""Tests für media.py mit ungewöhnlichen Dateinamen, Tags und Umgebungen (echtes ffmpeg)."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe fehlt"
)

SRC = str(Path(__file__).resolve().parents[1] / "src")


def _make(path, *extra):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=64x64:rate=5",
         "-g", "5", "-c:v", "mpeg4", *extra, f"file:{path}"],
        check=True, stdin=subprocess.DEVNULL,
    )
    return path


@pytest.fixture(autouse=True)
def private_tempdir(media, monkeypatch, tmp_path):
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(media.tempfile, "tempdir", str(tmp_path / "tmp"))


def test_latin1_tag_does_not_raise(media, tmp_path):
    video = _make(tmp_path / "v.mkv", "-metadata", "title=K@che")
    video.write_bytes(video.read_bytes().replace(b"K@che", b"K\xfcche"))
    meta = media.extract_metadata_and_thumb(str(video))
    assert meta["title"].startswith("K")
    assert meta["thumb_path"]
    assert len(media.split_video_if_needed(str(video), str(tmp_path), 1)) == 3


def test_ffmpeg_does_not_consume_stdin(tmp_path):
    video = _make(tmp_path / "v.mkv")
    code = (
        "import sys; from yt_upload import media; media.extract_metadata_and_thumb(sys.argv[1]);"
        "print(sys.stdin.read(), end='')"
    )
    env = {**os.environ, "PYTHONPATH": SRC, "TMPDIR": str(tmp_path / "tmp")}
    res = subprocess.run([sys.executable, "-c", code, str(video)], input="a.mkv\nb.mkv\n",
                         capture_output=True, text=True, env=env, check=True)
    assert res.stdout == "a.mkv\nb.mkv\n"


@pytest.mark.parametrize("name", ["100% Fun.mkv", "50%d.mkv"])
def test_percent_sign_in_filename(media, tmp_path, name):
    video = _make(tmp_path / name)
    segments = media.split_video_if_needed(str(video), str(tmp_path), 1)
    stem = name[:-4]
    assert [os.path.basename(s) for s in segments] == [f"{stem}_part{i:02d}.mkv" for i in range(3)]


@pytest.mark.parametrize("name", ["S01:E02.mkv", "-intro.mkv"])
def test_relative_name_ffmpeg_would_misread(pipeline, media, monkeypatch, tmp_path, name):
    _make(tmp_path / name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(media.time, "sleep", lambda _s: None)
    monkeypatch.setattr(pipeline, "upload_single_video", lambda **_k: "id")
    assert pipeline.process_single_file(name, manage_files=False)


def test_only_real_segments_are_removed(media, tmp_path):
    other = _make(tmp_path / "video_party.mkv")
    (tmp_path / "video_part07.mkv").write_bytes(b"alt")
    media.split_video_if_needed(str(_make(tmp_path / "video.mkv")), str(tmp_path), 1)
    assert other.exists()
    assert not (tmp_path / "video_part07.mkv").exists()


def test_failed_split_leaves_no_segments(media, monkeypatch, tmp_path):
    video = _make(tmp_path / "video.mkv")
    real_run = subprocess.run

    def run(cmd, **k):
        if cmd[0] == "ffmpeg":
            (tmp_path / "video_part00.mkv").write_bytes(b"halb")
            raise subprocess.CalledProcessError(228, cmd, stderr="No space left on device")
        return real_run(cmd, **k)

    monkeypatch.setattr(media.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        media.split_video_if_needed(str(video), str(tmp_path), 1)
    assert not (tmp_path / "video_part00.mkv").exists()


def test_heartbeat_while_waiting_for_file(media, monkeypatch, tmp_path):
    beats = []
    monkeypatch.setattr(media, "write_heartbeat", lambda: beats.append(1), raising=False)
    video = tmp_path / "leer.mkv"
    video.write_bytes(b"")
    assert not media.is_file_ready_and_valid(str(video), wait_interval=0, max_checks=3)
    assert len(beats) == 3
