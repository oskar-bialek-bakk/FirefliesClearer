"""Shared CLI helpers: load config, build dependencies."""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from io import TextIOWrapper
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from firefliesclearer.core.archiver import Archiver
from firefliesclearer.core.manifest import Manifest
from firefliesclearer.core.pipeline import Pipeline
from firefliesclearer.infra.archive_guard import ArchiveGuard
from firefliesclearer.infra.config import (
    AppConfig,
    load_config,
    user_config_path,
)
from firefliesclearer.infra.fireflies_client import FirefliesClient
from firefliesclearer.infra.lockfile import AnotherInstanceRunningError, LockFile
from firefliesclearer.infra.manifest_backed_repo import ManifestBackedRepository
from firefliesclearer.infra.onedrive import OneDriveDurability
from firefliesclearer.infra.pdf_renderer import ReportlabSummaryRenderer
from firefliesclearer.infra.system_clock import SystemClock
from firefliesclearer.ports.clock import Clock

console = Console()


def use_utf8_output() -> None:
    """Make redirected output safe for meeting titles outside the ANSI code page."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")


def exclusive(
    label: str, *, when: Callable[[dict[str, Any]], bool] = lambda _: True
) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Run a command only while no other one (or ``serve``) changes the archive.

    *when* receives the command's options and may skip the lock for dry runs.
    """

    def decorate(command: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(command)
        def wrapper(**options: Any) -> None:
            if not when(options):
                command(**options)
                return
            config_path = options.get("config") or user_config_path()
            config_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with LockFile(config_path.parent / ".serve.lock").acquire(url=label):
                    command(**options)
            except AnotherInstanceRunningError as exc:
                typer.echo(f"SKIPPED: {exc}")
                raise typer.Exit(code=2) from exc

        return wrapper

    return decorate


@dataclass
class Deps:
    config: AppConfig
    pipeline: Pipeline
    manifest: Manifest
    client: FirefliesClient
    clock: Clock
    # MeetingRepository for read paths. After Phase 6 cleanup this is always
    # ``ManifestBackedRepository(manifest)`` — the cache adapter — regardless
    # of ``[sync] enabled``. The flag now only controls whether the scheduler
    # runs; the read path is unconditional.  When omitted, defaults to the
    # cache adapter so legacy callers stay forward-compatible.
    scan_repo: object = field(default=None)

    def __post_init__(self) -> None:
        if self.scan_repo is None:
            self.scan_repo = ManifestBackedRepository(self.manifest)


def build_deps(*, config_override: Path | None = None) -> Deps:
    user_path = config_override or user_config_path()
    cfg = load_config(user_config=user_path)
    archive_root = cfg.archive.root_dir
    archive_root.mkdir(parents=True, exist_ok=True)
    manifest = Manifest.open(archive_root / "manifest.db")
    archiver = Archiver(
        archive_root=cfg.archive.files_root,
        staging_root=archive_root / "staging" if cfg.archive.storage_dir else None,
    )
    renderer = ReportlabSummaryRenderer()
    client = FirefliesClient(api_key=cfg.fireflies.api_key)
    clock = SystemClock()
    pipeline = Pipeline(
        repository=client,
        manifest=manifest,
        archiver=archiver,
        renderer=renderer,
        clock=clock,
        user_email=cfg.fireflies.user_email,
        delete_guard=(
            ArchiveGuard(OneDriveDurability()) if cfg.archive.require_cloud_sync else None
        ),
    )
    # Phase 6: cache adapter is unconditional; the [sync] flag now only
    # controls whether the scheduler runs.
    scan_repo = ManifestBackedRepository(manifest)
    return Deps(
        config=cfg,
        pipeline=pipeline,
        manifest=manifest,
        client=client,
        clock=clock,
        scan_repo=scan_repo,
    )
