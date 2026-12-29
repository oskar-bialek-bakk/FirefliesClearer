"""`firefliesclearer move-archive` — relocate archived files to storage_dir."""

from __future__ import annotations

from pathlib import Path

import typer

from firefliesclearer.cli import _common
from firefliesclearer.cli.app import app
from firefliesclearer.infra.archive_mover import meeting_folders, move_archive
from firefliesclearer.infra.config import user_config_path
from firefliesclearer.infra.onedrive import OneDriveDurability
from firefliesclearer.ports.file_durability import LocalDiskDurability
from firefliesclearer.web.lockfile import AnotherInstanceRunningError, LockFile


@app.command("move-archive")
def move_archive_command(
    apply: bool = typer.Option(False, "--apply", help="Actually copy (default: show the plan)."),
    delete_source: bool = typer.Option(
        False, "--delete-source", help="Remove local folders whose copy is verified and uploaded."
    ),
    upload_timeout_minutes: int = typer.Option(60, "--upload-timeout-minutes", min=0),
    config: Path | None = typer.Option(None, "--config"),  # noqa: B008
) -> None:
    """Move archived meetings from root_dir to [archive] storage_dir."""
    _common.use_utf8_output()
    config_path = config or user_config_path()
    try:
        with LockFile(config_path.parent / ".serve.lock").acquire(url="move-archive"):
            _move(config_path, apply, delete_source, upload_timeout_minutes)
    except AnotherInstanceRunningError as exc:
        typer.echo(str(exc))
        raise typer.Exit(code=2) from exc


def _move(config_path: Path, apply: bool, delete_source: bool, timeout_minutes: int) -> None:
    deps = _common.build_deps(config_override=config_path)
    archive = deps.config.archive
    if archive.storage_dir is None:
        typer.echo("Set [archive] storage_dir in the config first.")
        raise typer.Exit(code=2)
    folders = list(meeting_folders(archive.root_dir))
    typer.echo(f"{len(folders)} meeting folders: {archive.root_dir} -> {archive.storage_dir}")
    if not apply:
        typer.echo("Dry run. Re-run with --apply.")
        return
    report = move_archive(
        source_root=archive.root_dir,
        target_root=archive.storage_dir,
        staging_dir=archive.root_dir / "staging",
        manifest=deps.manifest,
        durability=OneDriveDurability() if archive.require_cloud_sync else LocalDiskDurability(),
        delete_source=delete_source,
        upload_timeout_seconds=timeout_minutes * 60,
        on_progress=typer.echo,
    )
    typer.echo(
        f"Copied: {report.copied}, already there: {report.already_there}, "
        f"local folders removed: {report.removed}, "
        f"not uploaded yet: {len(report.not_uploaded)}, failed: {len(report.failures)}"
    )
    for folder, reason in report.failures:
        typer.echo(f"  FAILED {folder.name}: {reason}")
    if report.failures or report.not_uploaded:
        raise typer.Exit(code=1)
