"""Meeting repository wrapper that caps Fireflies requests per run."""

from __future__ import annotations

from collections.abc import AsyncIterator, Coroutine
from datetime import datetime
from typing import Any

from firefliesclearer.core.models import ArtifactBundle, Meeting
from firefliesclearer.infra.fireflies_client import FirefliesClient, RateLimitedError
from firefliesclearer.ports.meeting_repository import MeetingFilter


class BudgetExhaustedError(RateLimitedError):
    """The run used up its own request allowance (Fireflies was not called)."""


class BudgetedRepository:
    """Counts every request and remembers whether Fireflies refused one.

    ``Pipeline`` turns exceptions into per-meeting failures, so callers read
    ``rate_limited`` here instead of waiting for a ``RateLimitedError``.
    """

    def __init__(self, client: FirefliesClient, *, max_requests: int) -> None:
        self._client = client
        self._max = max_requests
        self.used = 0
        self.rate_limited = False

    @property
    def remaining(self) -> int:
        return 0 if self.rate_limited else self._max - self.used

    async def list_meetings(self, filter: MeetingFilter) -> AsyncIterator[Meeting]:
        raise NotImplementedError("use list_meetings_page: it costs exactly one request")
        yield

    async def list_meetings_page(
        self, *, skip: int, limit: int, to_date: datetime | None = None
    ) -> AsyncIterator[Meeting]:
        self._spend()
        try:
            async for meeting in self._client.list_meetings_page(
                skip=skip, limit=limit, to_date=to_date
            ):
                yield meeting
        except RateLimitedError:
            self.rate_limited = True
            raise

    async def fetch_artifacts(self, meeting_id: str) -> ArtifactBundle:
        return await self._call(self._client.fetch_artifacts(meeting_id))

    async def delete_meeting(self, meeting_id: str) -> None:
        await self._call(self._client.delete_meeting(meeting_id))

    async def ping_user(self) -> str:
        return await self._call(self._client.ping_user())

    async def _call[T](self, operation: Coroutine[Any, Any, T]) -> T:
        try:
            self._spend()
        except BudgetExhaustedError:
            operation.close()
            raise
        try:
            return await operation
        except RateLimitedError:
            self.rate_limited = True
            raise

    def _spend(self) -> None:
        if self.remaining <= 0:
            raise BudgetExhaustedError("request budget for this run is used up")
        self.used += 1
