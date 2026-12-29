# OpenWolf

This project uses OpenWolf for context management. The always-on rules live in `.claude/rules/openwolf.md`; the hooks handle bookkeeping (anatomy index, memory log, read tracking) automatically.

For the full operating protocol (session handoff, memory discipline, bug logging), load the `openwolf` skill, or read `.wolf/OPENWOLF.md`. Regenerate the session handoff with `/handoff`.


# CLAUDE.md — FirefliesClearer

Project-specific guidance for Claude Code sessions in this repo.

## Architecture overview (v2.1)

Layered, ports-and-adapters style:

```
┌────────────────────────────────────────────────────┐
│ Presentation                                       │
│  ┌──────────────┐    ┌──────────────────────────┐  │
│  │ cli/         │    │ web/                     │  │
│  │ Typer cmds   │    │ FastAPI + HTMX templates │  │
│  └──────────────┘    └──────────────────────────┘  │
├────────────────────────────────────────────────────┤
│ application/                                       │
│  setup_service · scan_service · archive_service    │
│  purge_service · audit_service · preset_service    │
│  sync_service                                      │
├────────────────────────────────────────────────────┤
│ core/  (domain — pure)                             │
│  models · pipeline · rules · manifest · archiver   │
├────────────────────────────────────────────────────┤
│ ports/  (protocols)        infra/  (adapters)      │
│  clock                      system_clock           │
│  meeting_repository         fireflies_client       │
│  summary_renderer           pdf_renderer           │
│                             manifest_backed_repo   │
│                             sync_scheduler         │
│                             config · logging       │
│                             atomic_toml · fs       │
│                             log_retention          │
│                             open_folder            │
└────────────────────────────────────────────────────┘
```

## Local cache (v2.1)

Cleanup wizard reads come from a local SQLite mirror (`manifest.db`), not the live Fireflies API. `ScanService` always wires through `ManifestBackedRepository(manifest)`; mutations (`fetch_artifacts`, `delete_meeting`) still go to `FirefliesClient`. A background `SyncScheduler` runs incremental sync every 6 h and a weekly full reconciliation at 03:00 local; `[sync] enabled = false` only disables the scheduler — the read path is unconditional. The flip happened in the local-cache phases 1-6 (specs in `docs/superpowers/specs/2026-05-02-local-cache-design.md`).

## Unattended run and OneDrive storage

- `firefliesclearer daily` (dry run by default, `--apply` to act) is started by a scheduled Claude task. Every command that changes the archive (`daily`, `move-archive`, `archive`, `purge`, `run --apply`, `sync`) holds the same `.serve.lock` as `serve` through `cli/_common.py:exclusive`; when the app is open they exit with code 2.
- Every request goes through `infra/request_budget.py:BudgetedRepository` (`[daily] max_requests`, default 45 of the 50 allowed per day). `Pipeline` swallows `RateLimitedError`, so check `budget.rate_limited`, not exceptions. HTTP retries count too (`FirefliesClient.on_request`). It also spaces deletions, because Fireflies refuses more than 10 per minute.
- `[archive] storage_dir` holds the meeting files, `root_dir` keeps `manifest.db`, logs and staging. Never put `manifest.db` in a OneDrive folder.
- With `[archive] require_cloud_sync = true`, nothing archived is deleted, by `Pipeline` (via `delete_guard`), the daily run or `move-archive --delete-source`, until OneDrive reports each file as uploaded and checksums match (`infra/archive_guard.py`, `infra/onedrive.py`).

## Boundaries

- `web/` and `cli/` may import from `application/` and `core/`. They MUST NOT import from each other.
- `application/` may import from `core/` and `ports/`. It MUST NOT import from `infra/` directly — use `ports/` protocols.
- `core/` is pure: no IO, no async, no framework imports. Depends only on stdlib + Pydantic.
- `infra/` implements `ports/` protocols and contains all IO. May import from `core/` for domain types only.
- `ports/` defines Protocols. No implementation, no IO.

These boundaries are enforced by an `import-linter` contract in CI (Phase 9.8).

## Running tests

- Tests via `.venv/Scripts/pytest.exe` (Windows) or `.venv/bin/pytest` (Unix).
- mypy strict on `firefliesclearer/`: `.venv/Scripts/mypy.exe firefliesclearer`.
- Ruff: `.venv/Scripts/ruff.exe check firefliesclearer tests` and `.venv/Scripts/ruff.exe format --check firefliesclearer tests`.
- Pyproject sets `asyncio_mode = "auto"` — never add `@pytest.mark.asyncio` decorators.

## Web testing patterns

- `tests/web/conftest.py:configured_app` is the canonical fixture builder.
- `Manifest.open(path)` thread-pins; web tests use raw `sqlite3.connect(check_same_thread=False)` in the fixture.
- `TestClient` context-manager + `client.portal.call(...)` pattern for async ops (see `tests/web/routes/test_cleanup_step3.py`).
- HTMX POSTs are urlencoded (CSRF middleware rejects multipart). All POST forms include `<input type="hidden" name="_csrf" value="{{ request.cookies.get('ffc_csrf', '') }}">`.

## Common gotchas

- Pipeline.archive_one(meeting) and purge_one(meeting) take a `Meeting` object, not a meeting_id.
- `Manifest.open(path)`, NOT `Manifest(path)`. `Manifest.transition(mid, *, to=, at=, ...)` is keyword-only on `to`/`at`.
- Modern Starlette `TemplateResponse(request, "name.html", {ctx})` — the older dict-with-request form raises `TypeError`.
- Ruff selects `["E","F","W","I","N","UP","B","SIM","RUF"]` but NOT `SLF001`/`BLE001`. Don't add those noqa directives — they trip RUF100.
- Mypy class-scope name resolution gotcha: `class Foo: def list(self) -> list[Bar]: ...` fails mypy strict even with `from __future__ import annotations`. Workaround: alias `_List = builtins.list` (see `application/preset_service.py`).
- `tomli_w` cannot serialize Python `None`; use `model_dump(mode="json", exclude_none=True)` per Pydantic model before passing to `tomli_w.dump`.
- Pipeline._process_one / archive_one handle `MeetingState.KNOWN` rows by transitioning them to `PENDING` before archiving — the cache adapter pre-seeds rows in KNOWN state, and Pipeline used to silently skip them. If you add a new entry-state to the FSM, audit both branches.
- `asyncio.create_task(...)` results MUST be parked on `app.state.<name>` (e.g. `app.state.sync_scheduler_task`, `app.state.current_sync_task`) — otherwise GC kills the task and ruff RUF006 fires.
- For tests that need to seed `app.state.sync_lock` from outside the loop, use `client.portal.call(lock.acquire)` — `asyncio.get_event_loop().run_until_complete` deadlocks against TestClient's portal-based loop.

## Safety invariants (non-negotiable)

1. Never delete a Fireflies meeting via the API/agent path unless its archive is verified on disk (file existence + non-zero + checksum recorded). This applies to `Pipeline.run`, the API-purge trickle scheduler, and any agent-initiated mutation. **Exception:** the user-initiated trash flow (cleanup wizard Step 3a typed-count gate) is an explicit override — the user is taking responsibility for skipping the backup; non-host trash rows still auto-mark with reason `non_host_no_api_delete` because no API call is possible. **Second exception (user decision 2026-12-29):** `firefliesclearer daily --apply` deletes meetings matching `[daily] trash_preset` through the API without an archive (reason `scheduled_trash_no_archive`). It never touches meetings younger than 21 days: the floor is `MIN_AGE_FLOOR_DAYS` in `application/daily_cleanup_service.py` and config cannot lower it.
2. Per-meeting transactional: one failure never aborts the run, only that meeting.
3. API key is redacted in all logs.
4. `run` defaults to dry-run; `--apply` required for mutations.
5. Crash mid-flight is safe: state stays at `archived`, never an inconsistent intermediate.

## Workflow rules

- TDD: tests first (RED → GREEN → REFACTOR), 80% coverage minimum, 100% on `core/pipeline.py` + `core/manifest.py`.
- Files <=400 lines, single responsibility.
- Immutable domain types (frozen dataclasses).
- No mutation of inputs; return new values.
- Conventional commits.
- Never hardcode secrets; API key from config file (precedence: CLI flag → env var → project config → user config).
