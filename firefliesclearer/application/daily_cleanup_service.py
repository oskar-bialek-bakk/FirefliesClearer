"""DailyCleanupService — unattended cleanup within a request budget.

Order of work, cheapest first, oldest meeting first, earlier failures last:
1. meetings archived earlier that still wait for deletion (1 request),
2. trash: deleted without an archive (1 request),
3. everything else: archive, then delete (2 requests).

Each stage stops on its own after three failures in a row, so rows that can
never be processed do not block the other stages. Whatever does not fit in today's budget waits for the next run.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Protocol, cast

from firefliesclearer.application.scan_service import ScanFilters, ScanService
from firefliesclearer.core.manifest import Manifest, MeetingRecord
from firefliesclearer.core.models import UNTITLED, Meeting, MeetingState
from firefliesclearer.core.pipeline import Pipeline
from firefliesclearer.core.rules import Rule, RuleEngine
from firefliesclearer.ports.clock import Clock

MIN_AGE_FLOOR_DAYS = 21
MAX_ARCHIVE_ATTEMPTS = 5
MAX_CONSECUTIVE_FAILURES = 3
_POLL_SECONDS = 5.0
_LIMIT_REASON = "request_limit_reached"

_DELETABLE = (MeetingState.ARCHIVED, MeetingState.DELETED_FAILED)


class RequestBudget(Protocol):
    rate_limited: bool

    @property
    def remaining(self) -> int: ...

    async def delete_meeting(self, meeting_id: str) -> None: ...

    async def wait_for_delete_slot(self) -> None: ...


class ArchiveCheck(Protocol):
    def is_uploaded(self, record: MeetingRecord) -> bool: ...

    def damage(self, record: MeetingRecord) -> str | None: ...


@dataclass(frozen=True, slots=True)
class DailyPlan:
    """Meetings to process, each group ordered oldest first."""

    to_delete: tuple[Meeting, ...] = ()
    trash: tuple[Meeting, ...] = ()
    to_archive: tuple[Meeting, ...] = ()
    given_up: tuple[Meeting, ...] = ()
    requests_needed: int = 0


@dataclass(slots=True)
class DailyReport:
    trashed: list[Meeting] = field(default_factory=list)
    archived: list[Meeting] = field(default_factory=list)
    deleted: list[Meeting] = field(default_factory=list)
    non_host: list[Meeting] = field(default_factory=list)
    waiting_for_cloud: list[Meeting] = field(default_factory=list)
    failures: list[tuple[Meeting, str]] = field(default_factory=list)
    stopped: str | None = None


class DailyCleanupService:
    def __init__(
        self,
        *,
        manifest: Manifest,
        pipeline: Pipeline,
        budget: RequestBudget,
        archive_check: ArchiveCheck,
        clock: Clock,
        user_email: str | None,
        min_age_days: int = MIN_AGE_FLOOR_DAYS,
        cloud_sync_timeout_seconds: float = 0.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._manifest = manifest
        self._pipeline = pipeline
        self._budget = budget
        self._archive_check = archive_check
        self._clock = clock
        self._user_email = user_email.lower() if user_email else None
        self._min_age = timedelta(days=max(min_age_days, MIN_AGE_FLOOR_DAYS))
        self._sync_timeout = cloud_sync_timeout_seconds
        self._sleep = sleep
        self._consecutive_failures = 0

    def plan(self, *, cleanup: ScanFilters, trash: ScanFilters | None) -> DailyPlan:
        if cleanup.is_empty():
            raise ValueError("the cleanup preset has no active filter")
        if trash is not None and trash.is_empty():
            raise ValueError("the trash preset has no active filter")
        now = self._clock.now()
        cleanup_rules = RuleEngine(cast("list[Rule]", ScanService._build_rules(cleanup)))
        trash_rules = (
            RuleEngine(cast("list[Rule]", ScanService._build_rules(trash))) if trash else None
        )

        to_delete: list[Meeting] = []
        trashed: list[Meeting] = []
        to_archive: list[Meeting] = []
        given_up: list[Meeting] = []
        candidates = self._manifest.list_known(include_archived=True)
        # Compared as datetimes: the manifest compares ISO text, which is wrong
        # for dates with different UTC offsets.
        rows = [
            (m, self._manifest.get(m.meeting_id))
            for m in candidates
            if m.meeting_date < now - self._min_age
        ]
        live = [(m, r) for m, r in rows if r is not None and r.state is not MeetingState.DELETED]
        # Rows that failed before go last, so they cannot block the healthy ones.
        for meeting, record in sorted(
            live, key=lambda row: (row[1].last_error is not None, row[0].meeting_date)
        ):
            if not cleanup_rules.evaluate(meeting, now=now).matched:
                continue
            if record.state in _DELETABLE:
                to_delete.append(meeting)
            elif (
                record.state is MeetingState.KNOWN
                and trash_rules is not None
                # An unknown title cannot justify deleting without an archive.
                and meeting.title != UNTITLED
                and trash_rules.evaluate(meeting, now=now).matched
            ):
                trashed.append(meeting)
            elif self._failed_attempts(meeting.meeting_id) < MAX_ARCHIVE_ATTEMPTS:
                to_archive.append(meeting)
            else:
                given_up.append(meeting)
        return DailyPlan(
            to_delete=tuple(to_delete),
            trash=tuple(trashed),
            to_archive=tuple(to_archive),
            given_up=tuple(given_up),
            requests_needed=sum(not self._is_non_host(m) for m in to_delete)
            + sum(not self._is_non_host(m) for m in trashed)
            + sum(self._archive_cost(m) for m in to_archive),
        )

    async def run(self, plan: DailyPlan) -> DailyReport:
        report = DailyReport()
        await self._delete_archived(plan.to_delete, report)
        self._consecutive_failures = 0
        for meeting in plan.trash:
            if self._is_non_host(meeting):
                self._mark_non_host(meeting, report)
                continue
            if self._must_stop(report):
                break
            await self._trash(meeting, report)
        await self._archive_and_delete(plan.to_archive, report)
        return report

    async def _trash(self, meeting: Meeting, report: DailyReport) -> None:
        await self._budget.wait_for_delete_slot()
        try:
            await self._budget.delete_meeting(meeting.meeting_id)
        except Exception as e:
            if not self._budget.rate_limited:
                self._manifest.set_last_error(meeting.meeting_id, str(e))
            self._fail(meeting, f"delete: {e}", report)
            return
        self._mark_deleted(meeting, "scheduled_trash_no_archive")
        self._consecutive_failures = 0
        report.trashed.append(meeting)

    async def _archive_and_delete(self, meetings: Sequence[Meeting], report: DailyReport) -> None:
        self._consecutive_failures = 0
        pending: list[Meeting] = []
        for meeting in meetings:
            # Keep one request in reserve for deleting each meeting archived so
            # far, so the budget is not spent on archives nobody deletes today.
            reserved = len(pending)
            if self._must_stop(report, needed=reserved + self._archive_cost(meeting)):
                break
            state = await self._pipeline.archive_one(meeting)
            if state is MeetingState.ARCHIVED:
                self._consecutive_failures = 0
                report.archived.append(meeting)
                pending.append(meeting)
            elif state is MeetingState.DELETED:
                self._consecutive_failures = 0
                report.archived.append(meeting)
                report.non_host.append(meeting)
            else:
                self._fail(meeting, self._last_error(meeting, state), report)
                if self._budget.rate_limited:
                    # Not a failed attempt of this meeting: see _failed_attempts.
                    self._manifest.transition(
                        meeting.meeting_id,
                        to=MeetingState.PENDING,
                        at=self._clock.now(),
                        details={"reason": _LIMIT_REASON},
                    )
        await self._delete_archived(pending, report)

    async def _delete_archived(self, meetings: Sequence[Meeting], report: DailyReport) -> None:
        self._consecutive_failures = 0
        waited = 0.0
        for meeting in meetings:
            if self._is_non_host(meeting):
                self._mark_non_host(meeting, report)
                continue
            if self._must_stop(report):
                break
            record = self._manifest.get(meeting.meeting_id)
            if record is None:
                continue
            problem = self._archive_check.damage(record)
            while (
                problem is None
                and not self._archive_check.is_uploaded(record)
                and waited < self._sync_timeout
            ):
                await self._sleep(_POLL_SECONDS)
                waited += _POLL_SECONDS
            uploaded = problem is None and self._archive_check.is_uploaded(record)
            if uploaded:
                await self._budget.wait_for_delete_slot()
                # Checked again after the waits, right before the deletion.
                problem = self._archive_check.damage(record)
                uploaded = self._archive_check.is_uploaded(record)
            if problem is not None:
                report.failures.append((meeting, f"archive check: {problem}"))
                continue
            if not uploaded:
                report.waiting_for_cloud.append(meeting)
                continue
            state = await self._pipeline.purge_one(meeting)
            if state is MeetingState.DELETED:
                self._consecutive_failures = 0
                report.deleted.append(meeting)
            else:
                self._fail(meeting, self._last_error(meeting, state), report)

    def _must_stop(self, report: DailyReport, *, needed: int = 1) -> bool:
        if self._budget.rate_limited:
            report.stopped = "request limit reached"
        elif self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            report.stopped = f"a stage ended after {MAX_CONSECUTIVE_FAILURES} failures in a row"
        elif self._budget.remaining < needed:
            report.stopped = "request budget for this run is used up"
        else:
            return False
        return True

    def _fail(self, meeting: Meeting, reason: str, report: DailyReport) -> None:
        self._consecutive_failures += 1
        if self._budget.rate_limited:
            # Not this meeting's fault; it is retried on the next run.
            report.stopped = "request limit reached"
            return
        report.failures.append((meeting, reason))

    def _last_error(self, meeting: Meeting, state: MeetingState) -> str:
        record = self._manifest.get(meeting.meeting_id)
        return f"{state.value}: {record.last_error if record else 'unknown'}"

    def _failed_attempts(self, meeting_id: str) -> int:
        log = self._manifest.state_log(meeting_id)
        failed = sum(entry.to_state.value.startswith("failed_") for entry in log)
        limited = sum(entry.details == {"reason": _LIMIT_REASON} for entry in log)
        return failed - limited

    def _archive_cost(self, meeting: Meeting) -> int:
        return 1 if self._is_non_host(meeting) else 2

    def _mark_non_host(self, meeting: Meeting, report: DailyReport) -> None:
        """Fireflies lets only the host delete, so no request is spent."""
        self._mark_deleted(meeting, "non_host_no_api_delete")
        report.non_host.append(meeting)

    def _mark_deleted(self, meeting: Meeting, reason: str) -> None:
        self._manifest.transition(
            meeting.meeting_id,
            to=MeetingState.DELETED,
            at=self._clock.now(),
            details={"reason": reason},
        )

    def _is_non_host(self, meeting: Meeting) -> bool:
        return bool(
            self._user_email
            and meeting.host_email
            and meeting.host_email.lower() != self._user_email
        )
