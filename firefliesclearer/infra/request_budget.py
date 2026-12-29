"""Meeting repository wrapper that caps Fireflies requests per run."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from datetime import datetime
from typing import Any

from firefliesclearer.core.models import ArtifactBundle, Meeting
from firefliesclearer.infra.fireflies_client import FirefliesClient, RateLimitedError
from firefliesclearer.ports.meeting_repository import MeetingFilter

logger = logging.getLogger(__name__)

# Fireflies accepts 10 deletions per minute on every plan. One deletion can take
# up to four HTTP attempts, so a new one starts only after at most six recent.
_DELETES_PER_WINDOW = 7
_DELETE_WINDOW_SECONDS = 61.0


class BudgetExhaustedError(RateLimitedError):
    """The run used up its own request allowance (Fireflies was not called)."""


class BudgetedRepository:
    """Counts every HTTP attempt and remembers whether one was refused.

    ``rate_limited`` covers both a refusal by Fireflies and a used-up budget.

    ``Pipeline`` turns exceptions into per-meeting failures, so callers read
    ``rate_limited`` here instead of waiting for a ``RateLimitedError``.
    """

    def __init__(
        self,
        client: FirefliesClient,
        *,
        max_requests: int,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sleep = sleep
        self._monotonic = monotonic
        self._delete_attempts: deque[float] = deque(maxlen=_DELETES_PER_WINDOW)
        self._deleting = False
        self._client = client
        client.on_request = self._spend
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
        try:
            async for meeting in self._client.list_meetings_page(
                skip=skip, limit=limit, to_date=to_date
            ):
                yield meeting
        except RateLimitedError as e:
            logger.warning("request refused: %s", e)
            self.rate_limited = True
            raise

    async def fetch_artifacts(self, meeting_id: str) -> ArtifactBundle:
        return await self._call(self._client.fetch_artifacts(meeting_id))

    async def delete_meeting(self, meeting_id: str) -> None:
        self._deleting = True
        try:
            await self._call(self._client.delete_meeting(meeting_id))
        finally:
            self._deleting = False

    async def wait_for_delete_slot(self) -> None:
        """Sleep until one more deletion fits in the per-minute limit.

        Separate from ``delete_meeting`` so that callers can check the archive
        after the wait, right before deleting.
        """
        if len(self._delete_attempts) < _DELETES_PER_WINDOW:
            return
        wait = self._delete_attempts[0] + _DELETE_WINDOW_SECONDS - self._monotonic()
        if wait > 0:
            await self._sleep(wait)

    async def ping_user(self) -> str:
        return await self._call(self._client.ping_user())

    async def _call[T](self, operation: Coroutine[Any, Any, T]) -> T:
        try:
            return await operation
        except RateLimitedError as e:
            logger.warning("request refused: %s", e)
            self.rate_limited = True
            raise

    def _spend(self) -> None:
        if self.remaining <= 0:
            raise BudgetExhaustedError("request budget for this run is used up")
        self.used += 1
        if self._deleting:
            self._delete_attempts.append(self._monotonic())
