"""Tests for BudgetedRepository against the real client."""

from __future__ import annotations

import httpx
import pytest
import respx

from firefliesclearer.infra.fireflies_client import FirefliesClient, TransientServerError
from firefliesclearer.infra.request_budget import BudgetedRepository, BudgetExhaustedError

URL = "https://api.fireflies.ai/graphql"
OK = httpx.Response(200, json={"data": {"deleteTranscript": {"id": "m"}}})


def _repo(max_requests: int) -> BudgetedRepository:
    client = FirefliesClient(api_key="x", retry_base_seconds=0.0)
    return BudgetedRepository(client, max_requests=max_requests)


@respx.mock
async def test_client_retries_count_towards_the_budget():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503), OK])
    repo = _repo(5)
    await repo.delete_meeting("m")
    assert route.call_count == repo.used == 2 and repo.remaining == 3


@respx.mock
async def test_no_request_is_sent_beyond_the_budget():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503), OK])
    repo = _repo(1)
    with pytest.raises(BudgetExhaustedError):
        await repo.delete_meeting("m")
    assert route.call_count == 1 and repo.rate_limited


async def test_auto_paginating_list_is_rejected():
    with pytest.raises(NotImplementedError):
        async for _ in _repo(1).list_meetings(None):  # type: ignore[arg-type]
            pass


@respx.mock
async def test_partial_meeting_is_a_failed_fetch():
    error = {"path": ["transcript", "summary"], "code": "request_timeout"}
    body = {"data": {"transcript": {"id": "m", "summary": None}}, "errors": [error]}
    respx.post(URL).mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(TransientServerError, match="summary"):
        await _repo(5).fetch_artifacts("m")
