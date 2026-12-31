"""
Tests für inotify_tree.InotifyTree (eigener ctypes-Wrapper statt des PyPI-
Pakets "inotify") gegen echte Dateisystem-Events - läuft in CI unter Linux.
"""
import errno
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest


def _collect(tree, action, timeout_s=1):
    """Führt action() in einem Thread aus und sammelt alle Nicht-None-Events."""
    threading.Thread(target=action).start()
    return [e for e in tree.event_gen(yield_nones=True, timeout_s=timeout_s) if e is not None]


def _mask(mod):
    return mod.IN_CLOSE_WRITE | mod.IN_MOVED_TO


class TestInotifyTree:
    def test_reports_close_write_with_path_and_filename(self, inotify_tree, tmp_path):
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))

        def act():
            time.sleep(0.1)
            (tmp_path / "video.mkv").write_bytes(b"x")

        events = _collect(tree, act)
        assert (None, ["IN_CLOSE_WRITE"], str(tmp_path), "video.mkv") in events

    def test_reports_moved_to(self, inotify_tree, tmp_path):
        src_dir = tmp_path / "outside"
        src_dir.mkdir()
        watched = tmp_path / "watched"
        watched.mkdir()
        (src_dir / "video.mp4").write_bytes(b"x")
        tree = inotify_tree.InotifyTree(str(watched), mask=_mask(inotify_tree))

        def act():
            time.sleep(0.1)
            shutil.move(str(src_dir / "video.mp4"), str(watched / "video.mp4"))

        events = _collect(tree, act)
        assert any("IN_MOVED_TO" in e[1] and e[3] == "video.mp4" for e in events)

    def test_watches_subdirectories_created_after_start(self, inotify_tree, tmp_path):
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))

        def act():
            time.sleep(0.1)
            (tmp_path / "sub").mkdir()
            time.sleep(0.3)
            (tmp_path / "sub" / "video.mkv").write_bytes(b"x")

        events = _collect(tree, act)
        assert (None, ["IN_CLOSE_WRITE"], str(tmp_path / "sub"), "video.mkv") in events

    def test_does_not_report_events_outside_mask(self, inotify_tree, tmp_path):
        (tmp_path / "existing.mkv").write_bytes(b"x")
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))

        def act():
            time.sleep(0.1)
            os.remove(tmp_path / "existing.mkv")

        assert _collect(tree, act) == []

    def test_event_gen_yields_none_when_idle_and_ends_after_timeout(self, inotify_tree, tmp_path):
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))
        start = time.monotonic()
        events = list(tree.event_gen(yield_nones=True, timeout_s=1))
        assert events and all(e is None for e in events)
        assert time.monotonic() - start < 3

    def test_works_without_epoll(self, inotify_tree, tmp_path, monkeypatch):
        # FreeBSD hat inotify (ab 14.5), aber kein epoll - der Wrapper darf
        # epoll daher gar nicht erst benötigen.
        monkeypatch.delattr(select, "epoll", raising=False)
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))

        def act():
            time.sleep(0.1)
            (tmp_path / "video.mkv").write_bytes(b"x")

        assert _collect(tree, act)

    def test_close_is_idempotent(self, inotify_tree, tmp_path):
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))
        tree.close()
        tree.close()


def test_events_survive_leaving_the_generator(inotify_tree, tmp_path):
    """Der Dämon bricht event_gen() nach der ersten Datei ab - die zweite darf nicht verloren gehen."""
    tree = inotify_tree.InotifyTree(str(tmp_path), mask=inotify_tree.IN_CLOSE_WRITE)
    try:
        (tmp_path / "a.mp4").write_bytes(b"x")
        (tmp_path / "b.mp4").write_bytes(b"x")
        found = [next(e for e in tree.event_gen(timeout_s=2) if e)[3] for _ in range(2)]
    finally:
        tree.close()
    assert found == ["a.mp4", "b.mp4"]


class TestFilesInNewDirectories:
    """Dateien, die schon im Ordner lagen, bevor der Watch stand, blieben unbemerkt."""

    def test_directory_moved_in_reports_its_files(self, inotify_tree, tmp_path):
        outside = tmp_path / "outside"
        (outside / "deep").mkdir(parents=True)
        (outside / "deep" / "video.mkv").write_bytes(b"x")
        watched = tmp_path / "watched"
        watched.mkdir()
        tree = inotify_tree.InotifyTree(str(watched), mask=_mask(inotify_tree))

        events = _collect(tree, lambda: outside.rename(watched / "new"))

        assert (None, ["IN_MOVED_TO"], str(watched / "new" / "deep"), "video.mkv") in events

    def test_file_written_right_after_mkdir_is_reported(self, inotify_tree, tmp_path):
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))
        # Beides, bevor event_gen() die Events liest und den Watch setzen kann
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "video.mkv").write_bytes(b"x")

        events = [e for e in tree.event_gen(timeout_s=1) if e is not None]

        assert (None, ["IN_CREATE"], str(tmp_path / "sub"), "video.mkv") in events


class TestLostWatchesAndEvents:
    def test_missing_root_raises(self, inotify_tree, tmp_path):
        """Vorher: still ohne Watch weitergelaufen, der Dämon hätte nie etwas gesehen."""
        with pytest.raises(OSError):
            inotify_tree.InotifyTree(str(tmp_path / "missing"), mask=_mask(inotify_tree))

    def test_unwatchable_subdir_is_logged(self, inotify_tree, tmp_path, monkeypatch, caplog):
        """z.B. fs.inotify.max_user_watches erreicht."""
        (tmp_path / "sub").mkdir()
        real_check = inotify_tree._check
        calls = []

        def limited(ret):
            calls.append(ret)
            if len(calls) > 2:  # inotify_init1 und die Wurzel gelingen noch
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_check(ret)

        monkeypatch.setattr(inotify_tree, "_check", limited)
        inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))

        assert str(tmp_path / "sub") in caplog.text

    def test_queue_overflow_is_reported(self, inotify_tree, tmp_path, monkeypatch):
        """Der Kernel meldet verworfene Events mit wd=-1 - das wurde still übergangen."""
        tree = inotify_tree.InotifyTree(str(tmp_path), mask=_mask(inotify_tree))
        monkeypatch.setattr(
            tree, "_read_events",
            lambda: iter([(-1, inotify_tree.IN_Q_OVERFLOW, "")])
        )
        (tmp_path / "wakeup").write_bytes(b"x")

        events = tree.event_gen(yield_nones=False, timeout_s=1)
        assert next(events, None) == (None, ["IN_Q_OVERFLOW"], str(tmp_path), "")


def test_umlaut_name_matches_file_under_latin1_locale(tmp_path):
    """
    Pfade kodiert Python mit der Locale, Event-Namen wurden fest als UTF-8
    gelesen: unter de_DE.ISO-8859-1 passte ein Umlaut-Name dann zu keiner Datei.
    """
    locale_dir = tmp_path / "locale"
    locale_dir.mkdir()
    built = shutil.which("localedef") and subprocess.run(
        ["localedef", "-c", "-i", "de_DE", "-f", "ISO-8859-1", str(locale_dir / "de_DE.ISO-8859-1")],
        capture_output=True, check=False)
    if not (locale_dir / "de_DE.ISO-8859-1").is_dir():
        pytest.skip(f"Locale nicht baubar: {built}")
    watched = tmp_path / "watched"
    watched.mkdir()
    code = (
        "import os, sys\n"
        "from yt_upload import inotify_tree as it\n"
        "assert sys.getfilesystemencoding() == 'iso8859-1', sys.getfilesystemencoding()\n"
        "tree = it.InotifyTree(sys.argv[1], it.IN_CLOSE_WRITE)\n"
        "open(os.path.join(os.fsencode(sys.argv[1]), 'ü.mkv'.encode()), 'wb').close()\n"
        "ev = next(e for e in tree.event_gen(timeout_s=2) if e)\n"
        "assert os.path.exists(os.path.join(ev[2], ev[3])), ascii(ev)\n"
    )
    src = Path(__file__).resolve().parent.parent / "src"
    result = subprocess.run(
        [sys.executable, "-c", code, str(watched)], capture_output=True, text=True, check=False,
        env={"LOCPATH": str(locale_dir), "LC_ALL": "de_DE.ISO-8859-1", "PYTHONPATH": str(src), "PYTHONUTF8": "0"})
    assert result.returncode == 0, result.stderr
