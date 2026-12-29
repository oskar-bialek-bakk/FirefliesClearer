"""Tests for DailyCleanupService."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from firefliesclearer.application.daily_cleanup_service import (
    MAX_ARCHIVE_ATTEMPTS,
    DailyCleanupService,
    DailyReport,
)
from firefliesclearer.application.purge_service import PurgeService
from firefliesclearer.application.scan_service import ScanFilters
from firefliesclearer.core.archiver import Archiver
from firefliesclearer.core.manifest import Manifest
from firefliesclearer.core.models import UNTITLED, Meeting, MeetingState
from firefliesclearer.core.pipeline import Pipeline
from firefliesclearer.infra import archive_guard
from firefliesclearer.infra.archive_guard import ArchiveGuard
from firefliesclearer.infra.request_budget import BudgetedRepository
from tests.fakes.fake_fireflies_client import FakeFirefliesClient
from tests.fakes.fake_renderer import FakeSummaryRenderer
from tests.fakes.frozen_clock import FrozenClock

NOW = datetime(2026, 12, 29, 8, 0, tzinfo=UTC)
CLEANUP = ScanFilters(older_than_days=30)
TRASH = ScanFilters(older_than_days=30, title_contains=("daily",))


def _meeting(mid: str, days: float, *, title: str = "Workshop", host: str = "me@x.com") -> Meeting:
    return Meeting(
        meeting_id=mid,
        title=title,
        meeting_date=NOW - timedelta(days=days),
        duration_minutes=10.0,
        host_email=host,
        participant_count=2,
    )


class Durability:
    """Reports files as uploaded after *polls_needed* sleeps."""

    def __init__(self, polls_needed: int = 0) -> None:
        self.polls_needed = polls_needed
        self.polls = 0

    def is_durable(self, path: Path) -> bool:
        return path.exists() and self.polls >= self.polls_needed

    async def sleep(self, _: float) -> None:
        self.polls += 1


class Env:
    def __init__(
        self,
        tmp_path: Path,
        meetings: list[Meeting],
        *,
        max_requests: int = 45,
        quota: int = 1000,
        durability: Durability | None = None,
        min_age_days: int = 21,
    ) -> None:
        self.manifest = Manifest.open(tmp_path / "manifest.db")
        self.client = FakeFirefliesClient(meetings, quota=quota)
        self.budget = BudgetedRepository(self.client, max_requests=max_requests)  # type: ignore[arg-type]
        self.durability = durability or Durability()
        clock = FrozenClock(NOW)
        for m in meetings:
            self.manifest.upsert_known(m, at=NOW)
        self.pipeline = Pipeline(
            repository=self.budget,
            manifest=self.manifest,
            archiver=Archiver(archive_root=tmp_path / "files", staging_root=tmp_path / "staging"),
            renderer=FakeSummaryRenderer(),
            clock=clock,
            user_email="me@x.com",
        )
        self.service = DailyCleanupService(
            manifest=self.manifest,
            pipeline=self.pipeline,
            budget=self.budget,
            archive_check=ArchiveGuard(self.durability),
            clock=clock,
            user_email="Me@X.com",
            min_age_days=min_age_days,
            cloud_sync_timeout_seconds=30,
            sleep=self.durability.sleep,
        )

    async def run(
        self, cleanup: ScanFilters = CLEANUP, trash: ScanFilters | None = TRASH
    ) -> DailyReport:
        return await self.service.run(self.service.plan(cleanup=cleanup, trash=trash))

    def state(self, mid: str) -> MeetingState:
        record = self.manifest.get(mid)
        assert record is not None
        return record.state


async def test_trash_is_deleted_without_archive_and_the_rest_after_archiving(tmp_path):
    env = Env(tmp_path, [_meeting("d", 40, title="Daily Team"), _meeting("w", 50)])
    report = await env.run()
    assert env.client.deleted == ["d", "w"]
    assert env.client.fetched == ["w"]
    assert env.manifest.state_log("d")[-1].details == {"reason": "scheduled_trash_no_archive"}
    record = env.manifest.get("w")
    assert record is not None and (Path(record.archive_path or "") / "audio.mp3").exists()
    assert [m.meeting_id for m in report.deleted] == ["w"]
    assert report.failures == [] and report.stopped is None


async def test_last_three_weeks_survive_even_a_preset_without_age(tmp_path):
    env = Env(
        tmp_path,
        [_meeting("new", 20.9, title="daily"), _meeting("old", 21.1, title="daily")],
        min_age_days=1,
    )
    await env.run(
        ScanFilters(title_contains=("daily",)),
        ScanFilters(title_contains=("daily",)),
    )
    assert env.client.deleted == ["old"]
    assert env.state("new") is MeetingState.KNOWN


async def test_meetings_between_floor_and_preset_age_are_kept(tmp_path):
    env = Env(tmp_path, [_meeting("a", 29), _meeting("b", 29, title="daily")])
    await env.run()
    assert env.client.requests == 0


async def test_archived_leftover_younger_than_the_preset_age_is_kept(tmp_path):
    env = Env(tmp_path, [_meeting("a", 10)])
    await env.pipeline.archive_one(_meeting("a", 10))
    await env.run()
    assert env.client.deleted == []


async def test_budget_is_never_exceeded_and_next_run_continues(tmp_path):
    meetings = [_meeting(f"d{i}", 60 - i, title="daily") for i in range(3)]
    meetings += [_meeting(f"w{i}", 60 - i) for i in range(3)]
    env = Env(tmp_path, meetings, max_requests=6)
    report = await env.run()
    # 3 trash + 1 archived and deleted; one request left is too few for another.
    assert env.client.deleted == ["d0", "d1", "d2", "w0"]
    assert env.budget.used == 5
    assert report.stopped is not None
    env.budget.used = 0
    await env.run()
    assert env.client.deleted[-2:] == ["w1", "w2"]


async def test_rate_limit_stops_the_run_without_reporting_failures(tmp_path):
    env = Env(tmp_path, [_meeting(f"d{i}", 60 - i, title="daily") for i in range(4)], quota=2)
    report = await env.run()
    assert env.client.deleted == ["d0", "d1"]
    assert report.failures == []
    assert report.stopped == "request limit reached"
    assert env.state("d2") is MeetingState.KNOWN


async def test_rate_limit_during_delete_of_archived_is_retried_next_run(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], quota=1)
    report = await env.run()
    assert env.state("w") is MeetingState.DELETED_FAILED
    assert report.stopped is not None
    env.client.quota = 100
    env.budget.rate_limited = False
    await env.run()
    assert env.client.deleted == ["w"] and env.client.fetched == ["w"]


async def test_waits_for_upload_before_deleting(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], durability=Durability(polls_needed=2))
    await env.run()
    assert env.durability.polls == 2
    assert env.client.deleted == ["w"]


async def test_not_uploaded_archive_is_not_deleted(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], durability=Durability(polls_needed=999))
    report = await env.run()
    assert env.client.deleted == []
    assert [m.meeting_id for m in report.waiting_for_cloud] == ["w"]
    assert env.state("w") is MeetingState.ARCHIVED


@pytest.mark.parametrize("damage", ["missing", "changed", "empty"])
async def test_damaged_archive_blocks_deletion(tmp_path, damage):
    env = Env(tmp_path, [_meeting("w", 40)])
    await env.pipeline.archive_one(_meeting("w", 40))
    record = env.manifest.get("w")
    assert record is not None
    audio = Path(record.archive_path or "") / "audio.mp3"
    if damage == "missing":
        audio.unlink()
    else:
        audio.write_bytes(b"" if damage == "empty" else b"other")
    report = await env.run()
    assert env.client.deleted == []
    assert "archive check" in report.failures[0][1]


async def test_non_host_trash_is_only_marked_locally(tmp_path):
    env = Env(tmp_path, [_meeting("d", 40, title="daily", host="other@x.com")])
    report = await env.run()
    assert env.client.requests == 0
    assert env.state("d") is MeetingState.DELETED
    assert len(report.non_host) == 1


async def test_non_host_meeting_is_archived_with_one_request(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40, host="other@x.com")], max_requests=1)
    report = await env.run()
    assert env.client.fetched == ["w"] and env.client.deleted == []
    assert len(report.archived) == len(report.non_host) == 1


async def test_failing_rows_go_last_and_do_not_block_healthy_ones(tmp_path):
    meetings = [_meeting(f"bad{i}", 90 - i, title="daily") for i in range(3)]
    meetings.append(_meeting("good", 40, title="daily"))
    env = Env(tmp_path, meetings)
    env.client.broken = {"bad0", "bad1", "bad2"}
    first = await env.run()
    assert first.stopped is not None and "3 failures" in first.stopped
    assert env.client.deleted == []
    await env.run()
    assert env.client.deleted == ["good"]


async def test_gives_up_on_a_meeting_that_never_archives(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)])
    env.client.broken = {"w"}
    for _ in range(MAX_ARCHIVE_ATTEMPTS):
        report = await env.run()
        assert len(report.failures) == 1
    plan = env.service.plan(cleanup=CLEANUP, trash=TRASH)
    assert plan.to_archive == ()
    assert [m.meeting_id for m in plan.given_up] == ["w"]


async def test_without_trash_preset_everything_is_archived(tmp_path):
    env = Env(tmp_path, [_meeting("d", 40, title="daily")])
    await env.run(trash=None)
    assert env.client.fetched == ["d"] and env.client.deleted == ["d"]


def test_plan_counts_requests_and_rejects_empty_filters(tmp_path):
    env = Env(tmp_path, [_meeting("d", 40, title="daily"), _meeting("w", 40)])
    assert env.service.plan(cleanup=CLEANUP, trash=TRASH).requests_needed == 3
    with pytest.raises(ValueError):
        env.service.plan(cleanup=ScanFilters(), trash=None)
    with pytest.raises(ValueError):
        env.service.plan(cleanup=CLEANUP, trash=ScanFilters())


async def test_hitting_the_limit_is_not_a_failed_attempt(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], quota=0)
    for _ in range(MAX_ARCHIVE_ATTEMPTS + 1):
        await env.run()
        env.budget.rate_limited = False
    env.client.quota = 100
    await env.run()
    assert env.client.deleted == ["w"]


async def test_archive_changed_while_waiting_for_upload_is_not_deleted(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], durability=Durability(polls_needed=1))
    original_sleep = env.durability.sleep

    async def sleep(seconds: float) -> None:
        next(tmp_path.rglob("audio.mp3")).write_bytes(b"changed elsewhere")
        await original_sleep(seconds)

    env.service._sleep = sleep
    report = await env.run()
    assert env.client.deleted == [] and "checksum" in report.failures[0][1]


async def test_unreadable_archive_does_not_stop_the_others(tmp_path, monkeypatch):
    env = Env(tmp_path, [_meeting("bad", 50), _meeting("ok", 40)])
    real = archive_guard.archive_problem

    def problem(folder, expected):
        if folder.name.endswith("_bad"):
            raise PermissionError("locked")
        return real(folder, expected)

    monkeypatch.setattr(archive_guard, "archive_problem", problem)
    report = await env.run()
    assert env.client.deleted == ["ok"] and "locked" in report.failures[0][1]


async def test_requests_needed_knows_meetings_hosted_by_others(tmp_path):
    other = "other@x.com"
    env = Env(
        tmp_path, [_meeting("d", 40, title="daily", host=other), _meeting("w", 40, host=other)]
    )
    assert env.service.plan(cleanup=CLEANUP, trash=TRASH).requests_needed == 1


async def test_pipeline_guard_refuses_without_calling_the_api(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], durability=Durability(polls_needed=1))
    await env.pipeline.archive_one(_meeting("w", 40))
    env.pipeline._delete_guard = ArchiveGuard(env.durability)
    assert await env.pipeline.purge_one(_meeting("w", 40)) is MeetingState.ARCHIVED
    assert env.client.deleted == []
    env.durability.polls = 1
    assert await env.pipeline.purge_one(_meeting("w", 40)) is MeetingState.DELETED


async def test_archived_leftover_of_another_host_costs_no_request(tmp_path):
    meeting = _meeting("w", 40, host="other@x.com")
    env = Env(tmp_path, [meeting], max_requests=1)
    env.pipeline._user_email_lc = None
    assert await env.pipeline.archive_one(meeting) is MeetingState.ARCHIVED
    report = await env.run()
    assert env.budget.used == 1 and env.client.deleted == []
    assert env.state("w") is MeetingState.DELETED and len(report.non_host) == 1


async def test_guard_refusal_reaches_the_purge_outcome(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)], durability=Durability(polls_needed=1))
    await env.pipeline.archive_one(_meeting("w", 40))
    env.pipeline._delete_guard = ArchiveGuard(env.durability)
    service = PurgeService(pipeline=env.pipeline, manifest=env.manifest)
    outcomes = [o async for o in service.purge_meetings([_meeting("w", 40)])]
    assert "not uploaded" in (outcomes[0].error or "")


async def test_meeting_without_a_known_title_is_never_trash(tmp_path):
    env = Env(tmp_path, [_meeting("u", 40, title=UNTITLED)])
    by_age = ScanFilters(older_than_days=30)
    await env.run(by_age, by_age)
    assert env.client.fetched == ["u"]


def test_age_floor_uses_the_real_time_of_dates_with_an_offset(tmp_path):
    zone = timezone(timedelta(hours=-5))
    young = replace(
        _meeting("y", 0, title="daily"),
        meeting_date=(NOW - timedelta(days=20, hours=22)).astimezone(zone),
    )
    old = replace(
        _meeting("o", 0, title="daily"),
        meeting_date=(NOW - timedelta(days=21, hours=1)).astimezone(timezone(timedelta(hours=9))),
    )
    env = Env(tmp_path, [young, old])
    by_title = ScanFilters(title_contains=("daily",))
    plan = env.service.plan(cleanup=by_title, trash=by_title)
    assert [m.meeting_id for m in plan.trash] == ["o"]


def test_guard_does_not_read_files_that_are_not_uploaded(tmp_path, monkeypatch):
    env = Env(tmp_path, [], durability=Durability(polls_needed=1))
    env.manifest.upsert_known(_meeting("w", 40), at=NOW)
    record = env.manifest.get("w")
    assert record is not None
    monkeypatch.setattr(archive_guard, "archive_problem", lambda *_: pytest.fail("hashed"))
    guard = ArchiveGuard(env.durability)
    assert "not uploaded" in (guard(replace(record, archive_path=str(tmp_path))) or "")


async def test_archive_is_checked_after_waiting_for_a_delete_slot(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)])

    async def damaging_wait() -> None:
        next(tmp_path.rglob("audio.mp3")).write_bytes(b"changed elsewhere")

    env.budget.wait_for_delete_slot = damaging_wait  # type: ignore[method-assign]
    report = await env.run()
    assert env.client.deleted == [] and "checksum" in report.failures[0][1]


async def test_upload_finishing_late_never_skips_the_delete_slot(tmp_path):
    env = Env(tmp_path, [_meeting("w", 40)])
    slots: list[str] = []

    async def slot() -> None:
        slots.append("slot")

    env.budget.wait_for_delete_slot = slot  # type: ignore[method-assign]
    env.service._sync_timeout = 0
    answers = iter([False, False])
    guard = ArchiveGuard(env.durability)
    guard.is_uploaded = lambda record: next(answers, True)  # type: ignore[method-assign]
    env.service._archive_check = guard
    await env.run()
    assert len(slots) == len(env.client.deleted)
