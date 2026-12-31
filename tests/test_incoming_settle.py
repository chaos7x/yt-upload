"""
Noch wachsende Dateien in IN_DIR (z.B. eine große Datei, die gerade
hineinkopiert wird) dürfen von Auto-Batch/Dämon weder angefasst noch nach
CORRUPT_DIR verschoben werden, bis sie INCOMING_SETTLE_SEC lang unverändert sind.
"""

import os
import time


def _age(path, seconds):
    """Setzt mtime in die Vergangenheit. ctime lässt sich nicht setzen, daher
    wird time.time() in den Tests für ältere Dateien stattdessen vorgestellt."""
    t = time.time() - seconds
    os.utime(path, (t, t))


def test_fresh_file_is_not_settled(fileutils, config, tmp_path):
    f = tmp_path / "v.mkv"
    f.write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    assert not fileutils.is_file_settled(str(f))


def test_old_file_is_settled(fileutils, config, tmp_path, monkeypatch):
    f = tmp_path / "v.mkv"
    f.write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    real_time = time.time
    monkeypatch.setattr(fileutils.time, "time", lambda: real_time() + 120)
    assert fileutils.is_file_settled(str(f))


def test_ctime_counts_even_if_mtime_is_old(fileutils, config, tmp_path):
    # rsync -t / cp -p setzen die mtime aufs Quelldatum zurück, ctime bleibt frisch
    f = tmp_path / "v.mkv"
    f.write_bytes(b"x")
    _age(f, 86400)
    config.INCOMING_SETTLE_SEC = 60
    assert not fileutils.is_file_settled(str(f))


def test_zero_disables_wait(fileutils, config, tmp_path):
    f = tmp_path / "v.mkv"
    f.write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 0
    assert fileutils.is_file_settled(str(f))


def test_missing_file_is_not_settled(fileutils, config, tmp_path):
    config.INCOMING_SETTLE_SEC = 60
    assert not fileutils.is_file_settled(str(tmp_path / "fehlt.mkv"))


def test_find_existing_video_skips_growing_file(daemon, config, tmp_path):
    (tmp_path / "wachsend.mkv").write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    assert daemon.find_existing_video(str(tmp_path)) is None


def test_find_existing_video_returns_settled_file(daemon, fileutils, config, tmp_path, monkeypatch):
    (tmp_path / "fertig.mkv").write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    real_time = time.time
    monkeypatch.setattr(fileutils.time, "time", lambda: real_time() + 120)
    assert daemon.find_existing_video(str(tmp_path)) == str(tmp_path / "fertig.mkv")


def _dirs(config, tmp_path, monkeypatch):
    for name in ("in", "work", "done", "corrupt", "retry"):
        d = tmp_path / name
        d.mkdir()
        monkeypatch.setattr(config, f"{name.upper()}_DIR", str(d))
    return tmp_path / "in", tmp_path / "corrupt", tmp_path / "work"


def test_growing_file_stays_in_incoming(pipeline, config, tmp_path, monkeypatch):
    in_dir, corrupt_dir, work_dir = _dirs(config, tmp_path, monkeypatch)
    video = in_dir / "gross.mkv"
    video.write_bytes(b"halb kopiert")
    config.INCOMING_SETTLE_SEC = 60

    def _forbidden(*_a, **_k):
        raise AssertionError("ffprobe-Prüfung darf bei wachsender Datei nicht laufen")

    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", _forbidden)
    pipeline.process_single_file(str(video), args=None)

    assert video.is_file()
    assert list(corrupt_dir.iterdir()) == []
    assert list(work_dir.iterdir()) == []


def test_file_growing_again_during_check_is_not_corrupt(pipeline, config, tmp_path, monkeypatch):
    in_dir, corrupt_dir, _ = _dirs(config, tmp_path, monkeypatch)
    video = in_dir / "gross.mkv"
    video.write_bytes(b"x")

    def _grows(path, *_a, **_k):
        with open(path, "ab") as f:
            f.write(b"mehr")
        return False

    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", _grows)
    pipeline.process_single_file(str(video), args=None)

    assert video.is_file()
    assert list(corrupt_dir.iterdir()) == []


def test_event_file_skips_settle_wait(pipeline, config, tmp_path, monkeypatch):
    # Per IN_MOVED_TO/IN_CLOSE_WRITE gemeldet: frische ctime (mv) darf nicht warten
    in_dir, _, work_dir = _dirs(config, tmp_path, monkeypatch)
    video = in_dir / "fertig.mkv"
    video.write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    checked = []

    def _invalid(path, *_a, **_k):
        checked.append(path)
        return False

    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", _invalid)
    pipeline.process_single_file(str(video), args=None, wait_for_settle=False)

    assert checked == [str(video)]


def test_not_settled_log_names_time(pipeline, config, tmp_path, monkeypatch, caplog):
    in_dir, _, _ = _dirs(config, tmp_path, monkeypatch)
    video = in_dir / "neu.mkv"
    video.write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60
    with caplog.at_level("INFO"):
        pipeline.process_single_file(str(video), args=None)
    assert "wird ab ca. " in caplog.text


class _FakeAdapter:
    def __init__(self, events):
        self._events = events

    def event_gen(self, **_k):
        yield from self._events


def test_daemon_marks_event_input(daemon, config, tmp_path):
    (tmp_path / "v.mkv").write_bytes(b"x")
    config.INCOMING_SETTLE_SEC = 60  # Scan überspringt die frische Datei
    adapter = _FakeAdapter([(None, ["IN_MOVED_TO"], str(tmp_path), "v.mkv")])
    assert daemon.wait_for_input(str(tmp_path), inotify_adapter=adapter) == str(tmp_path / "v.mkv")
    assert daemon.last_input_from_event is True


def test_daemon_scan_input_not_marked(daemon, config, tmp_path):
    (tmp_path / "v.mkv").write_bytes(b"x")
    daemon.last_input_from_event = True
    assert daemon.wait_for_input(str(tmp_path), inotify_adapter=_FakeAdapter([])) == str(tmp_path / "v.mkv")
    assert daemon.last_input_from_event is False


def test_settled_invalid_file_still_goes_to_corrupt(pipeline, config, tmp_path, monkeypatch):
    in_dir, corrupt_dir, _ = _dirs(config, tmp_path, monkeypatch)
    video = in_dir / "kaputt.mkv"
    video.write_bytes(b"x")
    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", lambda *_a, **_k: False)

    pipeline.process_single_file(str(video), args=None)

    assert not video.exists()
    assert [p.name for p in corrupt_dir.iterdir()] == ["kaputt.mkv"]


def test_config_and_env(config, tmp_path, monkeypatch):
    conf = tmp_path / "upload.conf"
    conf.write_text("[settings]\nincoming_settle_seconds = 300\n")
    monkeypatch.setattr(config, "CONF_PATH", str(conf))
    monkeypatch.setattr(config, "CONF_D_DIR", str(tmp_path / "nope"))
    monkeypatch.delenv("INCOMING_SETTLE_SECONDS", raising=False)
    config.load_configuration()
    assert config.INCOMING_SETTLE_SEC == 300
    monkeypatch.setenv("INCOMING_SETTLE_SECONDS", "120")
    config.load_configuration()
    assert config.INCOMING_SETTLE_SEC == 120
    monkeypatch.setenv("INCOMING_SETTLE_SECONDS", "abc")
    config.load_configuration()
    assert config.INCOMING_SETTLE_SEC == 300


def test_future_mtime_does_not_block_forever(fileutils, config, tmp_path, monkeypatch):
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    real_time = fileutils.time.time
    future = real_time() + 86400
    os.utime(video, (future, future))
    monkeypatch.setattr(fileutils.time, "time", lambda: real_time() + 120)
    assert fileutils.is_file_settled(str(video), 60)


def test_clock_set_back_does_not_block_forever(fileutils, config, tmp_path, monkeypatch):
    """Uhr nach dem Kopieren um einen Tag zurückgestellt: mtime und ctime liegen dann in der Zukunft."""
    video = tmp_path / "v.mkv"
    video.write_bytes(b"x")
    real_time = fileutils.time.time
    monkeypatch.setattr(fileutils.time, "time", lambda: real_time() - 86400)
    assert fileutils.is_file_settled(str(video), 60)
    monkeypatch.setattr(fileutils.time, "time", lambda: real_time() - 10)
    assert not fileutils.is_file_settled(str(video), 60)
