"""Stand-in for FirefliesClient that records every request."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import datetime

from firefliesclearer.core.models import ArtifactBundle, Meeting
from firefliesclearer.infra.fireflies_client import FirefliesError, RateLimitedError


class FakeFirefliesClient:
    def __init__(self, meetings: list[Meeting] | None = None, *, quota: int = 1000) -> None:
        self.meetings = list(meetings or [])
        self.quota = quota
        self.broken: set[str] = set()
        self.deleted: list[str] = []
        self.fetched: list[str] = []
        self.requests = 0
        self.on_request: Callable[[], None] | None = None

    def _request(self) -> None:
        if self.on_request is not None:
            self.on_request()
        if self.requests >= self.quota:
            raise RateLimitedError("too many requests")
        self.requests += 1

    async def ping_user(self) -> str:
        self._request()
        return "me@x.com"

    async def list_meetings_page(
        self, *, skip: int, limit: int, to_date: datetime | None = None
    ) -> AsyncIterator[Meeting]:
        self._request()
        for m in self.meetings[skip : skip + limit]:
            yield m

    async def fetch_artifacts(self, meeting_id: str) -> ArtifactBundle:
        self._request()
        self.fetched.append(meeting_id)
        audio = None if meeting_id in self.broken else b"audio-" + meeting_id.encode()
        return ArtifactBundle(audio_bytes=audio, transcript_markdown="# t", summary_payload={})

    async def delete_meeting(self, meeting_id: str) -> None:
        self._request()
        if meeting_id in self.broken:
            raise FirefliesError("no privileges")
        self.deleted.append(meeting_id)
        self.meetings = [m for m in self.meetings if m.meeting_id != meeting_id]
