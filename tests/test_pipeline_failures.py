"""
Tests für Fehlerfälle in process_single_file(), bei denen früher Dateien
liegen blieben, doppelt oder gar nicht hochgeladen wurden.
"""

import json
import os
from argparse import Namespace
from types import SimpleNamespace

import pytest

META = {
    "title": "Titel", "description": "Text", "purl": None, "genre": None, "date": None,
    "recording_start": None, "artist": None, "thumb_path": None, "duration": 100,
}


@pytest.fixture
def env(pipeline, config, monkeypatch, tmp_path):
    """Pipeline-Verzeichnisse plus Attrappen; uploads sammelt die upload_single_video()-Aufrufe."""
    dirs = {}
    for name in ("in", "work", "done", "corrupt", "retry", "tmp"):
        dirs[name] = tmp_path / name
        dirs[name].mkdir()
        if name != "tmp":
            monkeypatch.setattr(config, f"{name.upper()}_DIR", str(dirs[name]))
    monkeypatch.setattr(pipeline.tempfile, "tempdir", str(dirs["tmp"]))
    e = SimpleNamespace(uploads=[], meta=dict(META), fail_on=None, split=None, **{f"{k}_dir": v for k, v in dirs.items()})

    def upload(**k):
        if e.fail_on is not None and len(e.uploads) == e.fail_on:
            e.fail_on = None
            raise RuntimeError("simulierter Fehler")
        e.uploads.append(k)
        return f"id{len(e.uploads)}"

    def split(work_path, output_dir=None, segment_time_sec=None):
        return e.split(work_path, output_dir) if e.split else [work_path]

    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", lambda p, *_a, **_k: os.path.exists(p))
    monkeypatch.setattr(pipeline, "extract_metadata_and_thumb", lambda *_a, **_k: dict(e.meta))
    monkeypatch.setattr(pipeline, "split_video_if_needed", split)
    monkeypatch.setattr(pipeline, "upload_single_video", upload)
    return e


def _names(directory):
    return sorted(p.name for p in directory.iterdir())


def _two_parts(work_path, output_dir):
    stem, ext = os.path.splitext(os.path.basename(work_path))
    parts = [os.path.join(output_dir or os.path.dirname(work_path), f"{stem}_part{i:02d}{ext}") for i in range(2)]
    for p in parts:
        with open(p, "wb") as f:
            f.write(b"part")
    return parts


def _video(directory, name="video.mkv", content=b"inhalt"):
    path = directory / name
    path.write_bytes(content)
    return path


class TestSplitFailure:
    def _boom(self, work_path, output_dir):
        _two_parts(work_path, output_dir)
        raise RuntimeError("ffmpeg kaputt")

    def test_split_error_moves_file_to_corrupt_and_does_not_raise(self, pipeline, env):
        env.split = self._boom
        pipeline.process_single_file(str(_video(env.in_dir)))
        assert _names(env.corrupt_dir) == ["video.mkv"]
        assert "video.mkv" not in _names(env.work_dir)

    def test_split_error_in_manual_mode_removes_temp_segments(self, pipeline, env):
        env.split = self._boom
        video = _video(env.in_dir)
        pipeline.process_single_file(str(video), manage_files=False)
        assert video.exists()
        assert _names(env.tmp_dir) == []

    def test_failed_move_to_done_goes_to_retry(self, pipeline, env, config, monkeypatch):
        """Schon hochgeladen, aber DONE_DIR nicht beschreibbar: nicht abstürzen, Fortschritt behalten."""
        monkeypatch.setattr(config, "DONE_DIR", str(env.tmp_dir / "fehlt" / "done"))
        pipeline.process_single_file(str(_video(env.in_dir)))
        assert _names(env.retry_dir) == ["video.mkv"]
        monkeypatch.setattr(config, "DONE_DIR", str(env.done_dir))
        os.rename(env.retry_dir / "video.mkv", env.in_dir / "video.mkv")
        pipeline.process_single_file(str(env.in_dir / "video.mkv"))
        assert len(env.uploads) == 1
        assert _names(env.done_dir) == ["video.mkv"]


class TestGeneratedThumbnail:
    @pytest.fixture
    def thumb(self, env, fileutils, monkeypatch):
        monkeypatch.setattr(fileutils.tempfile, "tempdir", str(env.tmp_dir))
        path = env.tmp_dir / "yt_thumb_1_1.jpg"
        path.write_bytes(b"jpg")
        env.meta["thumb_path"] = str(path)
        return path

    def test_every_part_gets_the_thumbnail(self, pipeline, youtube_api, env, thumb, monkeypatch):
        env.split = _two_parts
        ids, thumbs = iter(["a", "b"]), []
        monkeypatch.setattr(youtube_api, "get_access_token", lambda *_a: "tok")
        monkeypatch.setattr(youtube_api, "_init_upload_session", lambda *_a: "url")
        monkeypatch.setattr(youtube_api, "_upload_chunks", lambda *_a: next(ids))
        monkeypatch.setattr(youtube_api, "add_video_to_playlist", lambda *_a, **_k: True)
        monkeypatch.setattr(youtube_api, "_set_thumbnail", lambda _s, vid, *_a: thumbs.append(vid))
        monkeypatch.setattr(pipeline, "upload_single_video", youtube_api.upload_single_video)
        pipeline.process_single_file(str(_video(env.in_dir)))
        assert thumbs == ["a", "b"]
        assert not thumb.exists()

    def test_thumbnail_is_removed_after_failed_upload(self, pipeline, env, thumb):
        env.fail_on = 0
        pipeline.process_single_file(str(_video(env.in_dir)))
        assert not thumb.exists()


def test_file_vanishing_during_check_does_not_raise(pipeline, env):
    pipeline.process_single_file(str(env.in_dir / "weg.mkv"))
    assert _names(env.corrupt_dir) == []


class TestExitCode:
    def _main(self, main_module, monkeypatch, *argv):
        monkeypatch.setattr(main_module.sys, "argv", ["yt-upload", *argv])
        monkeypatch.setattr(main_module, "setup_logging", lambda: None)
        monkeypatch.setattr(main_module.config, "load_configuration", lambda **_k: None)
        main_module.main()

    def test_failed_manual_upload_exits_with_1_but_tries_all_files(self, main_module, env, monkeypatch):
        env.fail_on = 0
        files = [str(_video(env.in_dir, n)) for n in ("a.mkv", "b.mkv")]
        with pytest.raises(SystemExit) as exc:
            self._main(main_module, monkeypatch, *files)
        assert exc.value.code == 1
        assert [os.path.basename(u["file_path"]) for u in env.uploads] == ["b.mkv"]

    def test_successful_manual_upload_exits_normally(self, main_module, env, monkeypatch):
        self._main(main_module, monkeypatch, str(_video(env.in_dir)))
        assert len(env.uploads) == 1


class TestProgressIdentity:
    def test_other_video_with_same_name_is_uploaded_completely(self, pipeline, env):
        env.split = _two_parts
        env.fail_on = 1
        pipeline.process_single_file(str(_video(env.in_dir)))
        assert _names(env.retry_dir) == ["video.mkv"]
        env.uploads.clear()
        pipeline.process_single_file(str(_video(env.in_dir, content=b"ein ganz anderes Video")))
        assert len(env.uploads) == 2

    def test_same_video_continues_after_retry(self, pipeline, env):
        env.split = _two_parts
        env.fail_on = 1
        pipeline.process_single_file(str(_video(env.in_dir)))
        os.rename(env.retry_dir / "video.mkv", env.in_dir / "video.mkv")
        pipeline.process_single_file(str(env.in_dir / "video.mkv"))
        assert [os.path.basename(u["file_path"]) for u in env.uploads] == ["video_part00.mkv", "video_part01.mkv"]

    def test_split_length_zero_survives_roundtrip(self, fileutils, tmp_path):
        work = str(_video(tmp_path))
        fileutils.save_segment_progress(work, {"video.mkv": "id"}, 0)
        assert fileutils.load_progress_segment_time(work) == 0


def test_progress_follows_renamed_file_in_retry(pipeline, env, config, monkeypatch):
    monkeypatch.setattr(config, "ALLOW_OVERWRITE", False)
    _video(env.retry_dir, content=b"schon da")
    env.split = _two_parts
    env.fail_on = 1
    pipeline.process_single_file(str(_video(env.in_dir)))
    assert _names(env.retry_dir) == ["video.mkv", "video_1.mkv"]
    os.rename(env.retry_dir / "video_1.mkv", env.in_dir / "video_1.mkv")
    pipeline.process_single_file(str(env.in_dir / "video_1.mkv"))
    assert [os.path.basename(u["file_path"]) for u in env.uploads] == ["video_part00.mkv", "video_1_part01.mkv"]


class TestProgressFileRobustness:
    def test_failed_write_keeps_previous_progress(self, fileutils, monkeypatch, tmp_path):
        work = str(_video(tmp_path))
        fileutils.save_segment_progress(work, {"a": "1"})

        def disk_full(_data, f):
            f.write("{")
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(fileutils.json, "dump", disk_full)
        fileutils.save_segment_progress(work, {"a": "1", "b": "2"})
        assert fileutils.load_segment_progress(work) == {"a": "1"}
        assert _names(tmp_path) == [".video.mkv.progress.json", "video.mkv"]

    def test_invalid_utf8_is_treated_as_no_progress(self, fileutils, tmp_path):
        work = str(_video(tmp_path))
        (tmp_path / ".video.mkv.progress.json").write_bytes(b'{"a": "\xff"}')
        assert fileutils.load_segment_progress(work) == {}


class TestLongFilenames:
    NAME = "ü" * 124 + ".mkv"  # 252 Bytes, 255 sind erlaubt

    def test_progress_is_saved(self, fileutils, tmp_path):
        work = str(_video(tmp_path, self.NAME))
        fileutils.save_segment_progress(work, {"a": "1"})
        assert fileutils.load_segment_progress(work) == {"a": "1"}

    def test_segment_names_fit_the_filesystem(self, media, monkeypatch, tmp_path):
        def run(cmd, **_k):
            if cmd[0] == "ffmpeg":
                for i in range(2):
                    with open(cmd[-1].replace("%02d", f"{i:02d}"), "wb") as f:
                        f.write(b"x")
            return SimpleNamespace(stdout="100\n", stderr="", returncode=0)

        monkeypatch.setattr(media.subprocess, "run", run)
        out = tmp_path / "out"
        out.mkdir()
        assert len(media.split_video_if_needed(str(tmp_path / self.NAME), str(out), 60)) == 2


class TestLongTitles:
    def test_part_number_survives(self, pipeline, env, text_utils):
        env.meta["title"] = "A" * 100
        env.split = _two_parts
        pipeline.process_single_file(str(_video(env.in_dir)))
        titles = [text_utils.truncate_title(u["title"]) for u in env.uploads]
        assert [t[-11:] for t in titles] == [" (Teil 1/2)", " (Teil 2/2)"]
        assert all(len(t) == 100 for t in titles)

    def test_title_template_number_survives(self, main_module):
        args = Namespace(title="A" * 100, title_template="{title} (Teil {n}/{total})")
        title = main_module._resolve_file_args(args, 0, 3).title
        assert len(title) == 100
        assert title.endswith("... (Teil 1/3)")
