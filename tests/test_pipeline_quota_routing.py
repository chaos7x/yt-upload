"""
Tests für process_single_file(manage_files=True) (Auto-Batch/Dämon-Modus):
ein QuotaExceededError (tägliches YouTube-API-Kontingent oder Kanal-Upload-
Limit erreicht) ist kein Problem mit der Videodatei selbst und muss deshalb
nach RETRY_DIR statt CORRUPT_DIR verschoben werden, auch wenn noch kein
Segment erfolgreich hochgeladen wurde (progress ist leer). Ein generischer
Fehler ohne jeden Fortschritt landet weiterhin in CORRUPT_DIR.
"""

import pytest

DEFAULT_META = {
    "title": "Titel",
    "description": "Beschreibung",
    "purl": None,
    "genre": None,
    "date": None,
    "artist": None,
    "thumb_path": None,
    "duration": 100,
}


def _patch_common(monkeypatch, pipeline, upload_side_effect):
    monkeypatch.setattr(pipeline, "is_file_ready_and_valid", lambda *_a, **_k: True)
    monkeypatch.setattr(pipeline, "extract_metadata_and_thumb", lambda *_a, **_k: dict(DEFAULT_META))
    monkeypatch.setattr(pipeline, "split_video_if_needed", lambda work_path, output_dir=None, segment_time_sec=None: [work_path])
    monkeypatch.setattr(pipeline, "upload_single_video", upload_side_effect)


def _setup_dirs(config, monkeypatch, tmp_path):
    work_dir = tmp_path / "work"
    corrupt_dir = tmp_path / "corrupt"
    retry_dir = tmp_path / "retry"
    for d in (work_dir, corrupt_dir, retry_dir):
        d.mkdir()
    monkeypatch.setattr(config, "WORK_DIR", str(work_dir))
    monkeypatch.setattr(config, "CORRUPT_DIR", str(corrupt_dir))
    monkeypatch.setattr(config, "RETRY_DIR", str(retry_dir))
    return corrupt_dir, retry_dir


class TestQuotaExceededRouting:
    def test_quota_exceeded_with_no_progress_goes_to_retry_not_corrupt(
        self, pipeline, config, tmp_path, monkeypatch, youtube_api
    ):
        video = tmp_path / "video.mp4"
        video.write_bytes(b"fake video content")
        corrupt_dir, retry_dir = _setup_dirs(config, monkeypatch, tmp_path)

        def failing_upload(**_k):
            raise youtube_api.QuotaExceededError("Nicht behebbarer 403-Fehler (quotaExceeded): Daily quota exceeded")

        _patch_common(monkeypatch, pipeline, failing_upload)

        pipeline.process_single_file(str(video))

        assert not video.exists()
        assert list(corrupt_dir.iterdir()) == []
        assert [p.name for p in retry_dir.iterdir()] == ["video.mp4"]

    def test_generic_permanent_error_with_no_progress_still_goes_to_corrupt(
        self, pipeline, config, tmp_path, monkeypatch, youtube_api
    ):
        """Regressionsschutz: nur QuotaExceededError bekommt die RETRY-Sonderbehandlung."""
        video = tmp_path / "video.mp4"
        video.write_bytes(b"fake video content")
        corrupt_dir, retry_dir = _setup_dirs(config, monkeypatch, tmp_path)

        def failing_upload(**_k):
            raise youtube_api.PermanentUploadError("Nicht behebbarer Fehler (400): invalidVideoMetadata")

        _patch_common(monkeypatch, pipeline, failing_upload)

        pipeline.process_single_file(str(video))

        assert not video.exists()
        assert [p.name for p in corrupt_dir.iterdir()] == ["video.mp4"]
        assert list(retry_dir.iterdir()) == []


class TestErrorsUnrelatedToTheFile:
    """Alles, was nicht an der Videodatei liegt, gehört nach RETRY_DIR."""

    def _run(self, pipeline, youtube_api, config, monkeypatch, tmp_path, init=None, put=None, token=None):
        import requests

        class R:
            def __init__(self, code, reason=None):
                self.status_code = code
                self.headers = {"Location": "url"}
                self.text = '{"error": {"errors": [{"reason": "%s"}]}}' % reason if reason else ""

        def answer(spec):
            if spec == "offline":
                raise requests.exceptions.ConnectionError("Name or service not known")
            return R(*spec)

        class Session:
            post = staticmethod(lambda *_a, **_k: answer(init or (200,)))
            put = staticmethod(lambda *_a, **_k: answer(put))

        def get_token(*_a, **_k):
            if token:
                raise token
            return "tok"

        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        corrupt_dir, retry_dir = _setup_dirs(config, monkeypatch, tmp_path)
        _patch_common(monkeypatch, pipeline, youtube_api.upload_single_video)
        monkeypatch.setattr(youtube_api.time, "sleep", lambda _s: None)
        monkeypatch.setattr(youtube_api.requests, "Session", Session)
        monkeypatch.setattr(youtube_api, "get_access_token", get_token)
        pipeline.process_single_file(str(video))
        return [p.name for p in retry_dir.iterdir()], [p.name for p in corrupt_dir.iterdir()]

    @pytest.mark.parametrize("answers", [
        {"init": "offline"},
        {"init": (503,)},
        {"init": (400, "uploadLimitExceeded")},
        {"init": (401,)},
        {"init": (403, "forbidden")},
        {"init": (403, "rateLimitExceeded")},
        {"put": "offline"},
        {"put": (503,)},
        {"put": (404,)},
        {"token": FileNotFoundError("Credentials-Datei nicht gefunden")},
        {"token": ValueError("unvollständig")},
        {"token": OSError("offline")},
    ], ids=str)
    def test_goes_to_retry(self, pipeline, youtube_api, config, monkeypatch, tmp_path, answers):
        assert self._run(pipeline, youtube_api, config, monkeypatch, tmp_path, **answers) == (["video.mp4"], [])

    @pytest.mark.parametrize("answers", [
        {"init": (400, "invalidTitle")},
        {"init": (403, "forbiddenPrivacySetting")},
        {"put": (400, "invalidVideoMetadata")},
    ], ids=str)
    def test_rejected_video_goes_to_corrupt(self, pipeline, youtube_api, config, monkeypatch, tmp_path, answers):
        assert self._run(pipeline, youtube_api, config, monkeypatch, tmp_path, **answers) == ([], ["video.mp4"])
