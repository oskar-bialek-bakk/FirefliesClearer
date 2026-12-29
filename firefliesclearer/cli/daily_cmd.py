"""`firefliesclearer daily` — unattended cleanup for a scheduler."""

from __future__ import annotations

import asyncio
import re
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import typer
from pydantic import BaseModel

from firefliesclearer.application.daily_cleanup_service import (
    DailyCleanupService,
    DailyPlan,
    DailyReport,
)
from firefliesclearer.application.preset_service import PresetNotFoundError, PresetService
from firefliesclearer.application.scan_service import ScanFilters, ScanService
from firefliesclearer.application.sync_service import SyncService
from firefliesclearer.cli import _common
from firefliesclearer.cli.app import app
from firefliesclearer.core.archiver import Archiver
from firefliesclearer.core.models import Meeting
from firefliesclearer.core.pipeline import Pipeline
from firefliesclearer.core.rules import Rule
from firefliesclearer.core.sync_types import SyncMode, SyncTrigger
from firefliesclearer.infra.archive_guard import ArchiveGuard
from firefliesclearer.infra.atomic_toml import write_atomic_toml
from firefliesclearer.infra.config import (
    ArchiveConfig,
    ConfigError,
    DailyConfig,
    Preset,
    ScanFiltersModel,
    user_config_path,
)
from firefliesclearer.infra.log_retention import sweep_old_logs
from firefliesclearer.infra.logging import setup_logging
from firefliesclearer.infra.onedrive import OneDriveDurability
from firefliesclearer.infra.pdf_renderer import ReportlabSummaryRenderer
from firefliesclearer.infra.request_budget import BudgetedRepository
from firefliesclearer.ports.file_durability import LocalDiskDurability
from firefliesclearer.web.wizard_session import filters_from_dict

_SAMPLE = Meeting("sample", "sample", datetime(2026, 1, 1, tzinfo=UTC), 0.0, "", 0)


@app.command()
@_common.exclusive("daily run")
def daily(
    apply: bool = typer.Option(
        False, "--apply", help="Sync, archive and delete (default: show the plan from the cache)."
    ),
    config: Path | None = typer.Option(None, "--config"),  # noqa: B008
) -> None:
    """Unattended cleanup driven by the [daily] config section.

    Exit codes: 0 done or stopped by the daily limit, 1 something failed,
    2 nothing was started (configuration problem or the app is open).
    """
    _common.use_utf8_output()
    config_path = config or user_config_path()
    try:
        asyncio.run(_daily(config_path, apply=apply))
    except ConfigError as exc:
        typer.echo(f"CONFIG: {exc}")
        raise typer.Exit(code=2) from exc


async def _daily(config_path: Path, *, apply: bool) -> None:
    deps = _common.build_deps(config_override=config_path)
    cfg = deps.config
    cleanup, trash = _load_filters(config_path, cfg.daily.cleanup_preset, cfg.daily.trash_preset)
    budget = BudgetedRepository(deps.client, max_requests=cfg.daily.max_requests)
    user_email = cfg.fireflies.user_email

    if apply:
        setup_logging(log_dir=cfg.archive.root_dir / "logs")
        sweep_old_logs(cfg.archive.root_dir, cfg.run.log_retention_days)
        if user_email is None:
            try:
                user_email = await budget.ping_user()
            except Exception as exc:
                typer.echo(f"STOPPED: cannot read the Fireflies account: {exc}")
                raise typer.Exit(code=0 if budget.rate_limited else 1) from exc
            _persist_user_email(config_path, user_email)
        # A full pass every day: an incremental one keeps outdated titles and
        # dates of known meetings, and those decide what gets deleted.
        outcome = await SyncService(repo=budget, manifest=deps.manifest, clock=deps.clock).run(
            mode=SyncMode.FULL,
            trigger=SyncTrigger.SCHEDULED,
        )
        if outcome.outcome != "success":
            typer.echo("STOPPED: could not refresh the meeting list; nothing was deleted.")
            raise typer.Exit(code=0 if budget.rate_limited else 1)
        typer.echo(f"Meeting list refreshed: {outcome.meetings_added} new.")

    staging = cfg.archive.root_dir / "staging" if cfg.archive.storage_dir else None
    service = DailyCleanupService(
        manifest=deps.manifest,
        pipeline=Pipeline(
            repository=budget,
            manifest=deps.manifest,
            archiver=Archiver(archive_root=cfg.archive.files_root, staging_root=staging),
            renderer=ReportlabSummaryRenderer(),
            clock=deps.clock,
            user_email=user_email,
        ),
        budget=budget,
        archive_check=ArchiveGuard(
            OneDriveDurability() if cfg.archive.require_cloud_sync else LocalDiskDurability()
        ),
        clock=deps.clock,
        user_email=user_email,
        min_age_days=cfg.daily.min_age_days,
        cloud_sync_timeout_seconds=(
            cfg.daily.cloud_sync_timeout_minutes * 60 if cfg.archive.require_cloud_sync else 0
        ),
    )
    plan = service.plan(cleanup=cleanup, trash=trash)
    if not apply:
        _print_plan(plan)
        return
    report = await service.run(plan)
    remaining = service.plan(cleanup=cleanup, trash=trash)
    _print_report(report, plan=remaining, used=budget.used, limit=cfg.daily.max_requests)
    if report.failures:
        raise typer.Exit(code=1)


def _load_filters(
    config_path: Path, cleanup_name: str | None, trash_name: str | None
) -> tuple[ScanFilters, ScanFilters | None]:
    _reject_unknown_keys(config_path, [name for name in (cleanup_name, trash_name) if name])
    presets = PresetService(config_path)
    try:
        cleanup = presets.get(cleanup_name) if cleanup_name else presets.get_default()
        trash = presets.get(trash_name) if trash_name else None
    except PresetNotFoundError as exc:
        raise ConfigError(str(exc)) from exc
    if cleanup is None:
        raise ConfigError("no default preset; set [daily] cleanup_preset")
    filters = [filters_from_dict(p.filters.model_dump()) if p else None for p in (cleanup, trash)]
    for f in filters:
        if f is None:
            continue
        if f.is_empty():
            raise ConfigError("a preset used by the daily run has no active filter")
        try:
            # Evaluating every rule once surfaces a bad regex or an impossible age.
            for rule in cast("list[Rule]", ScanService._build_rules(f)):
                rule.matches(_SAMPLE, now=_SAMPLE.meeting_date)
        except (re.error, OverflowError, ValueError) as exc:
            raise ConfigError(f"a preset used by the daily run is invalid: {exc}") from exc
    # Both presets together decide what is deleted without an archive.
    if filters[1] is not None and any(f and _uses_unreliable_fields(f) for f in filters):
        raise ConfigError(
            "with trash_preset set, the daily run may filter only by age and title: "
            "Fireflies sometimes reports other fields as empty"
        )
    assert filters[0] is not None
    return filters[0], filters[1]


def _reject_unknown_keys(config_path: Path, preset_names: list[str]) -> None:
    """A misspelled setting is otherwise ignored, which could widen a deletion."""
    with open(config_path, "rb") as f:
        raw = tomllib.load(f)
    names = {name.lower() for name in preset_names}
    sections: list[tuple[str, dict[str, Any], type[BaseModel]]] = [
        ("archive", raw.get("archive", {}), ArchiveConfig),
        ("daily", raw.get("daily", {}), DailyConfig),
    ]
    for preset in raw.get("presets", []):
        if preset.get("default") or str(preset.get("name", "")).lower() in names:
            label = f"preset {preset.get('name')!r}"
            sections.append((label, preset, Preset))
            sections.append((f"{label} filters", preset.get("filters", {}), ScanFiltersModel))
    for label, values, model in sections:
        unknown = sorted(set(values) - set(model.model_fields))
        if unknown:
            raise ConfigError(f"unknown setting in {label}: {', '.join(unknown)}")


def _uses_unreliable_fields(filters: ScanFilters) -> bool:
    """True for anything beyond age and title.

    The client turns fields that timed out into 0 / False / "", so a meeting
    could look short or untranscribed and be deleted without an archive.
    """
    by_age_and_title = ScanFilters(
        older_than_days=filters.older_than_days,
        title_contains=filters.title_contains,
        title_regex=filters.title_regex,
    )
    return filters != by_age_and_title


def _persist_user_email(config_path: Path, email: str) -> None:
    with open(config_path, "rb") as f:
        payload = tomllib.load(f)
    fireflies = {**payload.get("fireflies", {}), "user_email": email}
    write_atomic_toml(config_path, {**payload, "fireflies": fireflies})


def _print_group(label: str, meetings: Sequence[Meeting]) -> None:
    typer.echo(f"{label}: {len(meetings)}")
    for m in meetings:
        typer.echo(f"  {m.meeting_date:%Y-%m-%d}  {m.title}")


def _print_plan(plan: DailyPlan) -> None:
    typer.echo("Dry run, based on the local cache. Nothing was sent to Fireflies.")
    _print_group("Delete (already archived)", plan.to_delete)
    _print_group("Delete without an archive", plan.trash)
    _print_group("Archive, then delete", plan.to_archive)
    _print_group("Needs attention (archiving keeps failing)", plan.given_up)
    typer.echo(f"Requests needed: {plan.requests_needed}")


def _print_report(report: DailyReport, *, plan: DailyPlan, used: int, limit: int) -> None:
    _print_group("Deleted without an archive", report.trashed)
    _print_group("Archived", report.archived)
    _print_group("Deleted after archiving", report.deleted)
    _print_group("Hosted by someone else, only marked locally", report.non_host)
    _print_group("Archived, waiting for the OneDrive upload", report.waiting_for_cloud)
    _print_group("Needs attention (archiving keeps failing)", plan.given_up)
    typer.echo(f"Failed: {len(report.failures)}")
    for meeting, reason in report.failures:
        typer.echo(f"  {meeting.meeting_date:%Y-%m-%d}  {meeting.title}: {reason}")
    if report.stopped:
        typer.echo(f"Stopped early: {report.stopped}")
    left = len(plan.to_delete) + len(plan.trash) + len(plan.to_archive)
    typer.echo(f"Requests used: {used}/{limit}. Left for the next runs: {left}")
