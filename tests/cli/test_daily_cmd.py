"""Tests for `firefliesclearer daily` and `move-archive`."""

from __future__ import annotations

import io
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import tomli_w
from typer.testing import CliRunner

from firefliesclearer.application.purge_service import PurgeOutcome
from firefliesclearer.cli import _common
from firefliesclearer.cli.app import app
from firefliesclearer.cli.purge_cmd import _print_purge_outcomes
from firefliesclearer.core.models import Meeting, MeetingState
from firefliesclearer.infra.config import AppConfig, ConfigError, load_config
from firefliesclearer.infra.lockfile import LockFile
from tests.fakes.fake_fireflies_client import FakeFirefliesClient

runner = CliRunner()


def _meeting(mid: str, days: int, title: str) -> Meeting:
    date = datetime.now(tz=UTC) - timedelta(days=days)
    return Meeting(mid, title, date, 5.0, "me@x.com", 2)


def _preset(name: str, *, default: bool = False, **filters: Any) -> dict[str, Any]:
    return {
        "name": name,
        "default": default,
        "created_at": "2026-05-02T09:08:02Z",
        "filters": filters,
    }


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeFirefliesClient:
    fake = FakeFirefliesClient(
        [_meeting("new", 5, "Daily"), _meeting("d", 40, "Daily"), _meeting("w", 50, "Workshop")]
    )
    monkeypatch.setattr(_common, "FirefliesClient", lambda api_key: fake)
    monkeypatch.setattr("firefliesclearer.cli.daily_cmd.setup_logging", lambda **_: None)
    return fake


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    payload = {
        "fireflies": {"api_key": "x"},
        "archive": {"root_dir": str(tmp_path / "db"), "storage_dir": str(tmp_path / "cloud")},
        "presets": [
            _preset("Auto cleanup", default=True, older_than_days=30),
            _preset("Daily trash", older_than_days=30, title_contains=["daily"]),
        ],
        "daily": {"trash_preset": "Daily trash"},
    }
    path.write_text(tomli_w.dumps(payload), encoding="utf-8")
    return path


def _run(config: Path, *args: str) -> Any:
    return runner.invoke(app, [*args, "--config", str(config)])


def test_apply_syncs_cleans_up_and_stores_the_account_email(client, config, tmp_path):
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 0, result.output
    assert client.deleted == ["d", "w"]
    assert list((tmp_path / "cloud" / "archive").rglob("audio.mp3"))
    assert not (tmp_path / "db" / "archive").exists()
    assert (
        tomllib.loads(config.read_text(encoding="utf-8"))["fireflies"]["user_email"] == "me@x.com"
    )
    assert "Left for the next runs: 0" in result.output


def test_dry_run_sends_nothing(client, config):
    result = _run(config, "daily")
    assert result.exit_code == 0 and "Dry run" in result.output
    assert client.requests == 0


def test_limit_already_used_up_is_not_an_error(client, config):
    client.quota = 0
    assert _run(config, "daily", "--apply").exit_code == 0
    client.quota = 1
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 0 and "nothing was deleted" in result.output
    assert client.deleted == []


def test_own_budget_used_up_during_refresh_is_not_an_error(client, config):
    text = config.read_text(encoding="utf-8")
    config.write_text(text.replace("[daily]", "[daily]\nmax_requests = 1"), encoding="utf-8")
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 0 and "nothing was deleted" in result.output


def test_renamed_meeting_is_judged_by_its_current_title(client, config):
    client.quota = 3  # account, meeting list, end of list
    _run(config, "daily", "--apply")
    client.meetings = [replace(m, title="Workshop") for m in client.meetings]
    client.quota = 100
    assert _run(config, "daily", "--apply").exit_code == 0
    assert sorted(client.fetched) == ["d", "w"]


def test_titles_outside_the_ansi_code_page_can_be_printed(monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    _common.use_utf8_output()
    print("Spotkanie wdrożeniowe", flush=True)
    assert "wdrożeniowe" in raw.getvalue().decode("utf-8")


def test_open_app_skips_the_run(client, config):
    with LockFile(config.parent / ".serve.lock").acquire(url="http://x"):
        result = _run(config, "daily", "--apply")
    assert result.exit_code == 2 and "SKIPPED" in result.output
    assert client.requests == 0


def test_failure_gives_exit_code_1(client, config):
    client.broken = {"d"}
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 1 and "no privileges" in result.output
    assert client.deleted == ["w"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('trash_preset = "Daily trash"', 'trash_preset = "Nope"'),
        ("default = true", "default = false"),
        ("older_than_days = 30", "no_transcript = false"),
        ("[daily]", "[daily]\nmin_age_days = 20"),
        ("[daily]", "[daily]\nmin_age_day = 60"),
        ("[daily]", "[daliy]"),
        ("[archive]", "[archive]\nrequire_cloud_synk = true"),
        ("title_contains", "title_contain"),
        ("older_than_days = 30", "older_than_days = 1000000"),
        ("[daily]", "[daily"),
        ("older_than_days = 30", 'title_regex = "("'),
        ("older_than_days = 30", "older_than_days = 30\nno_transcript = true"),
        ("older_than_days = 30", "older_than_days = 30\nduration_below_minutes = 5"),
    ],
)
def test_broken_configuration_stops_before_any_request(client, config, old, new):
    text = config.read_text(encoding="utf-8")
    assert old in text
    config.write_text(text.replace(old, new), encoding="utf-8")
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 2 and "CONFIG" in result.output
    assert client.requests == 0


def test_protection_cannot_be_set_below_three_weeks(config):
    with pytest.raises(ConfigError):
        load_config(user_config=config, cli_overrides={"daily.min_age_days": 20})
    assert AppConfig.model_validate(
        {"fireflies": {"api_key": "x"}, "archive": {"root_dir": "r"}}
    ).archive.files_root == Path("r")


def test_move_archive_moves_existing_files(client, config, tmp_path):
    text = config.read_text(encoding="utf-8")
    storage = next(line for line in text.splitlines() if line.startswith("storage_dir"))
    config.write_text(text.replace(storage + "\n", ""), encoding="utf-8")
    assert _run(config, "daily", "--apply").exit_code == 0
    assert _run(config, "move-archive").exit_code == 2

    config.write_text(text, encoding="utf-8")
    assert "Dry run" in _run(config, "move-archive").output
    result = _run(config, "move-archive", "--apply", "--delete-source")
    assert result.exit_code == 0, result.output
    assert list((tmp_path / "cloud" / "archive").rglob("audio.mp3"))
    assert not (tmp_path / "db" / "archive" / "2026").exists()


@pytest.mark.parametrize("command", [("sync",), ("run", "--apply", "--yes")])
def test_other_commands_wait_for_their_turn(client, config, command):
    with LockFile(config.parent / ".serve.lock").acquire(url="daily run"):
        result = _run(config, *command)
    assert result.exit_code == 2 and "SKIPPED" in result.output
    assert client.requests == 0


def test_purge_counts_a_refused_deletion_as_failed(capsys):
    outcome = PurgeOutcome("m", "Title", MeetingState.ARCHIVED, "not deleted: damaged")
    _print_purge_outcomes([outcome])
    assert "failed=1" in capsys.readouterr().out


def test_cleanup_preset_is_limited_too_when_trash_is_set(client, config):
    text = config.read_text(encoding="utf-8")
    old = "older_than_days = 30"
    config.write_text(text.replace(old, old + "\nduration_below_minutes = 5", 1), encoding="utf-8")
    assert _run(config, "daily", "--apply").exit_code == 2
    assert client.requests == 0


def test_config_in_a_wrong_encoding_is_a_config_error(client, config):
    config.write_bytes(config.read_bytes() + "# \u017c".encode("cp1250"))
    result = _run(config, "daily", "--apply")
    assert result.exit_code == 2 and "CONFIG" in result.output


def test_move_archive_refuses_a_misspelled_safeguard(client, config):
    text = config.read_text(encoding="utf-8")
    config.write_text(
        text.replace("[archive]", "[archive]\nrequire_cloud_synk = true"), encoding="utf-8"
    )
    result = _run(config, "move-archive", "--apply", "--delete-source")
    assert result.exit_code == 2 and "require_cloud_synk" in result.output
