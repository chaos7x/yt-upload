"""
Tests für [split_hours] / SPLIT_HOURS_ARTISTS (eigene Split-Länge je ARTIST-Tag)
und --split-hours: manuell übergebene Dateien werden nur mit --split-hours gesplittet,
Artist-Regeln und split_hours gelten nur für Auto-Batch und Dämon.
"""

from argparse import Namespace

import pytest


def _load(config, tmp_path, monkeypatch, content, env=None, conf_d=None):
    path = tmp_path / "upload.conf"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(config, "CONF_PATH", str(path))
    conf_d_dir = ""
    if conf_d is not None:
        d = tmp_path / "conf.d"
        d.mkdir(exist_ok=True)
        (d / "split.conf").write_text(conf_d, encoding="utf-8")
        conf_d_dir = str(d)
    monkeypatch.setattr(config, "CONF_D_DIR", conf_d_dir)
    monkeypatch.delenv("SPLIT_HOURS", raising=False)
    monkeypatch.delenv("SPLIT_HOURS_ARTISTS", raising=False)
    if env is not None:
        monkeypatch.setenv("SPLIT_HOURS_ARTISTS", env)
    config.load_configuration()


class TestSplitHoursArtistsConfig:
    def test_section_is_parsed_lowercase(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[split_hours]\nStreamer = 5\nanderer = 2,5\nnie = 0\n")
        assert config.SPLIT_HOURS_ARTISTS == {"streamer": 5 * 3600, "anderer": 9000, "nie": 0}

    def test_invalid_value_is_ignored(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[split_hours]\nstreamer = viele\nok = 4\nneg = -1\n")
        assert config.SPLIT_HOURS_ARTISTS == {"ok": 4 * 3600}

    def test_conf_d_section(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[settings]\n", conf_d="[split_hours]\nstreamer = 6\n")
        assert config.SPLIT_HOURS_ARTISTS == {"streamer": 6 * 3600}

    def test_removed_entry_disappears_on_reload(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[split_hours]\nstreamer = 5\n")
        _load(config, tmp_path, monkeypatch, "[settings]\n")
        assert config.SPLIT_HOURS_ARTISTS == {}

    def test_does_not_touch_global_split_hours(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[settings]\nsplit_hours = 3\n[split_hours]\nstreamer = 5\n")
        assert config.SEGMENT_TIME_SEC == 3 * 3600

    def test_env_uses_semicolon_and_decimal_comma(self, config, tmp_path, monkeypatch):
        _load(config, tmp_path, monkeypatch, "[split_hours]\nstreamer = 5\n",
              env=" Streamer = 2,5 ; zweiter=1.5;;kaputt;dritter=x")
        assert config.SPLIT_HOURS_ARTISTS == {"streamer": 9000, "zweiter": 5400}


class TestChooseSegmentTime:
    META = {"artist": "Streamer"}

    def test_artist_rule_in_daemon_mode(self, pipeline, config, monkeypatch):
        monkeypatch.setattr(config, "SEGMENT_TIME_SEC", 3 * 3600)
        monkeypatch.setattr(config, "SPLIT_HOURS_ARTISTS", {"streamer": 5 * 3600})
        assert pipeline._choose_segment_time(None, self.META, manage_files=True) == 5 * 3600

    def test_artist_rule_zero_disables(self, pipeline, config, monkeypatch):
        monkeypatch.setattr(config, "SPLIT_HOURS_ARTISTS", {"streamer": 0})
        assert pipeline._choose_segment_time(None, self.META, manage_files=True) == 0

    @pytest.mark.parametrize("meta", [{"artist": "anderer"}, {"artist": None}, {}])
    def test_other_or_missing_artist_uses_default(self, pipeline, config, monkeypatch, meta):
        monkeypatch.setattr(config, "SEGMENT_TIME_SEC", 3 * 3600)
        monkeypatch.setattr(config, "SPLIT_HOURS_ARTISTS", {"streamer": 5 * 3600})
        assert pipeline._choose_segment_time(None, meta, manage_files=True) == 3 * 3600

    def test_manual_mode_ignores_artist_rule_and_config(self, pipeline, config, monkeypatch):
        monkeypatch.setattr(config, "SEGMENT_TIME_SEC", 3 * 3600)
        monkeypatch.setattr(config, "SPLIT_HOURS_ARTISTS", {"streamer": 5 * 3600})
        args = Namespace(split_time_sec=None)
        assert pipeline._choose_segment_time(args, self.META, manage_files=False) == 0

    def test_cli_wins_over_artist_rule(self, pipeline, config, monkeypatch):
        monkeypatch.setattr(config, "SPLIT_HOURS_ARTISTS", {"streamer": 5 * 3600})
        args = Namespace(split_time_sec=2 * 3600)
        assert pipeline._choose_segment_time(args, self.META, manage_files=False) == 2 * 3600


class TestSplitHoursCli:
    @pytest.mark.parametrize(("value", "expected"), [("3.5", 12600), ("3,5", 12600), ("0", 0)])
    def test_parsed_to_seconds(self, main_module, value, expected):
        args = main_module.parse_arguments(["video.mkv", "--split-hours", value])
        assert args.split_time_sec == expected

    def test_default_is_none(self, main_module):
        assert main_module.parse_arguments(["video.mkv"]).split_time_sec is None

    @pytest.mark.parametrize("value", ["viele", "-1"])
    def test_invalid_value_is_rejected(self, main_module, value):
        with pytest.raises(SystemExit):
            main_module.parse_arguments(["video.mkv", "--split-hours", value])
