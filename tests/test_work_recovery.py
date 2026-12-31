"""Tests für recover_work_files(): Wiederaufnahme nach einem hart beendeten Lauf."""

import pytest


@pytest.fixture
def dirs(config, monkeypatch, tmp_path):
    work, incoming = tmp_path / "work", tmp_path / "in"
    work.mkdir()
    incoming.mkdir()
    monkeypatch.setattr(config, "WORK_DIR", str(work))
    monkeypatch.setattr(config, "IN_DIR", str(incoming))
    return work, incoming


def _names(directory):
    return sorted(p.name for p in directory.iterdir())


def test_original_goes_back_but_segments_and_sidecars_stay(daemon, dirs):
    work, incoming = dirs
    for name in ("a.mkv", "a_part00.mkv", "b_part01.mkv", ".a.mkv.progress.json", ".yt-upload.lock", "notiz.txt"):
        (work / name).write_bytes(b"x")
    (work / "link.mkv").symlink_to(work / "notiz.txt")
    assert daemon.recover_work_files() == 1
    assert _names(incoming) == ["a.mkv"]
    assert "a.mkv" not in _names(work)
    assert len(_names(work)) == 6


def test_existing_file_in_incoming_is_not_overwritten(daemon, dirs):
    work, incoming = dirs
    (work / "a.mkv").write_bytes(b"alt")
    (incoming / "a.mkv").write_bytes(b"neu")
    assert daemon.recover_work_files() == 0
    assert (incoming / "a.mkv").read_bytes() == b"neu"
    assert (work / "a.mkv").read_bytes() == b"alt"


def test_missing_work_dir_is_no_error(daemon, config, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "WORK_DIR", str(tmp_path / "fehlt"))
    assert daemon.recover_work_files() == 0
