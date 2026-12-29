"""History page — Archived / Trash / All filter chip + no-archive badge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from selectolax.parser import HTMLParser

from firefliesclearer.core.models import Meeting, MeetingState

NOW = datetime(2026, 5, 6, 12, 0, tzinfo=UTC)


def _seed_archived(app, mid: str, title: str) -> None:
    m = Meeting(
        meeting_id=mid,
        title=title,
        meeting_date=NOW - timedelta(days=10),
        duration_minutes=60.0,
        host_email="oskar@example.com",
        participant_count=4,
    )
    app.state.deps.manifest.upsert_known(m, at=NOW)
    app.state.deps.manifest.transition(mid, to=MeetingState.PENDING, at=NOW)
    app.state.deps.manifest.transition(
        mid,
        to=MeetingState.ARCHIVED,
        at=NOW,
        archive_path="/tmp/archive",
        verified_at=NOW,
        sha256s={"audio": "x", "summary": "y", "transcript": "z"},
    )
    app.state.deps.manifest.transition(
        mid,
        to=MeetingState.DELETED,
        at=NOW,
        details={"reason": "manual_external_delete_via_wizard"},
    )


def _seed_trash(app, mid: str, title: str) -> None:
    m = Meeting(
        meeting_id=mid,
        title=title,
        meeting_date=NOW - timedelta(days=10),
        duration_minutes=15.0,
        host_email="oskar@example.com",
        participant_count=4,
    )
    app.state.deps.manifest.upsert_known(m, at=NOW)
    app.state.deps.manifest.transition(
        mid,
        to=MeetingState.DELETED,
        at=NOW,
        details={"reason": "manual_trash_via_wizard"},
    )


def test_history_renders_filter_chips(configured_app) -> None:
    _seed_archived(configured_app, "m_arch", "Archived item")
    _seed_trash(configured_app, "m_trash", "Trash item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time")
    assert r.status_code == 200
    doc = HTMLParser(r.text)
    chips = doc.css(".history-filter-chip")
    chip_labels = {c.text(deep=True).strip() for c in chips}
    assert chip_labels >= {"All", "Archived", "Trash"}


def test_history_filter_archived_only_excludes_trash(configured_app) -> None:
    _seed_archived(configured_app, "m_arch", "Archived item")
    _seed_trash(configured_app, "m_trash", "Trash item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time&kind=archived")
    assert r.status_code == 200
    text = r.text
    assert "Archived item" in text
    assert "Trash item" not in text


def test_history_filter_trash_only_excludes_archived(configured_app) -> None:
    _seed_archived(configured_app, "m_arch", "Archived item")
    _seed_trash(configured_app, "m_trash", "Trash item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time&kind=trash")
    assert r.status_code == 200
    text = r.text
    assert "Trash item" in text
    assert "Archived item" not in text


def test_history_trash_row_renders_no_archive_badge(configured_app) -> None:
    _seed_trash(configured_app, "m_trash", "Trash item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time")
    doc = HTMLParser(r.text)
    row = doc.css_first("tr[data-meeting-id='m_trash']")
    assert row is not None
    assert row.css_first(".badge-no-archive") is not None


def test_history_archive_row_does_not_render_badge(configured_app) -> None:
    _seed_archived(configured_app, "m_arch", "Archived item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time")
    doc = HTMLParser(r.text)
    row = doc.css_first("tr[data-meeting-id='m_arch']")
    assert row is not None
    assert row.css_first(".badge-no-archive") is None


def test_history_filter_trash_includes_non_host_auto_marked_rows(configured_app) -> None:
    """Non-host trash rows from Step 3a (reason ``non_host_no_api_delete``,
    archive_path NULL) MUST appear under the kind=trash filter."""
    m = Meeting(
        meeting_id="m_nonhost_trash",
        title="Their standup",
        meeting_date=NOW - timedelta(days=10),
        duration_minutes=15.0,
        host_email="other@example.com",
        participant_count=4,
    )
    configured_app.state.deps.manifest.upsert_known(m, at=NOW)
    configured_app.state.deps.manifest.transition(
        "m_nonhost_trash",
        to=MeetingState.DELETED,
        at=NOW,
        details={"reason": "non_host_no_api_delete"},
    )
    # Also seed a non-host ARCHIVED-then-DELETED row (different code path:
    # archive_path is set). It should NOT appear under kind=trash.
    m2 = Meeting(
        meeting_id="m_nonhost_archive",
        title="Their archived meeting",
        meeting_date=NOW - timedelta(days=10),
        duration_minutes=60.0,
        host_email="other@example.com",
        participant_count=4,
    )
    configured_app.state.deps.manifest.upsert_known(m2, at=NOW)
    configured_app.state.deps.manifest.transition(
        "m_nonhost_archive", to=MeetingState.PENDING, at=NOW
    )
    configured_app.state.deps.manifest.transition(
        "m_nonhost_archive",
        to=MeetingState.ARCHIVED,
        at=NOW,
        archive_path="/tmp/archive",
        verified_at=NOW,
        sha256s={"audio": "x", "summary": "y", "transcript": "z"},
    )
    configured_app.state.deps.manifest.transition(
        "m_nonhost_archive",
        to=MeetingState.DELETED,
        at=NOW,
        details={"reason": "non_host_no_api_delete"},
    )
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r_trash = c.get("/history?range=all-time&kind=trash")
        r_archived = c.get("/history?range=all-time&kind=archived")
    assert "Their standup" in r_trash.text
    assert "Their archived meeting" not in r_trash.text
    assert "Their archived meeting" in r_archived.text
    assert "Their standup" not in r_archived.text


def test_history_chips_preserve_custom_date_range(configured_app) -> None:
    """Regression (B3): chip links must include from/to when range==custom so
    switching kind (e.g. All → Archived) doesn't drop the date filter."""
    _seed_archived(configured_app, "m_arch", "Archived item")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=custom&from=2026-01-01&to=2026-12-31")
    assert r.status_code == 200
    doc = HTMLParser(r.text)
    chips = doc.css(".history-filter-chip")
    for chip in chips:
        href = chip.attributes.get("href") or ""
        # Every chip link must carry the custom date boundaries.
        assert "from=2026-01-01" in href, (
            f"Chip '{chip.text().strip()}' href missing 'from': {href!r}"
        )
        assert "to=2026-12-31" in href, f"Chip '{chip.text().strip()}' href missing 'to': {href!r}"


def test_history_pagination_preserves_kind_filter(configured_app) -> None:
    """Regression (B3): pagination links must carry kind= when a kind filter
    is active, so clicking Next doesn't reset to All."""
    # Seed enough archived rows to trigger pagination (PAGE_SIZE=50).
    for i in range(55):
        _seed_archived(configured_app, f"m_arch_{i}", f"Archived {i}")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time&kind=archived")
    assert r.status_code == 200
    doc = HTMLParser(r.text)
    # Pagination nav should be present.
    pagination = doc.css_first("nav.pagination")
    assert pagination is not None, "Expected pagination to appear with 55 rows"
    # All pagination links must include kind=archived.
    for a in pagination.css("a"):
        href = a.attributes.get("href") or ""
        assert "kind=archived" in href, f"Pagination link missing kind=archived: {href!r}"


def test_history_filter_total_reflects_kind_filtered_count(configured_app) -> None:
    """When kind != all, the displayed total must equal the filtered row
    count, not the unfiltered DB count."""
    _seed_archived(configured_app, "m_arch1", "Archived 1")
    _seed_archived(configured_app, "m_arch2", "Archived 2")
    _seed_archived(configured_app, "m_arch3", "Archived 3")
    _seed_trash(configured_app, "m_trash1", "Trash 1")
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        r = c.get("/history?range=all-time&kind=trash")
    text = r.text
    # 1 trash item — total should reflect that.
    assert "1 meeting" in text or " 1 " in text
    # 4 unfiltered total should NOT be displayed.
    assert "4 meeting" not in text


def test_history_filter_trash_includes_meetings_deleted_by_the_daily_run(configured_app) -> None:
    manifest = configured_app.state.deps.manifest
    m = Meeting("m_daily", "Daily standup", NOW - timedelta(days=40), 15.0, "o@example.com", 4)
    manifest.upsert_known(m, at=NOW)
    manifest.transition(
        "m_daily",
        to=MeetingState.DELETED,
        at=NOW,
        details={"reason": "scheduled_trash_no_archive"},
    )
    with TestClient(configured_app) as c:
        c.get("/?token=T")
        assert "Daily standup" in c.get("/history?range=all-time&kind=trash").text
        assert "Daily standup" not in c.get("/history?range=all-time&kind=archived").text
