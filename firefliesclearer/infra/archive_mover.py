"""Relocate archived meetings to another folder without ever risking a copy.

Each meeting folder is copied, the copy is compared by checksum, the manifest
is pointed at it, and only then, once the copy is durable (uploaded to the
cloud), may the source be removed. Safe to interrupt and run again.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from firefliesclearer.core.archiver import REQUIRED_FILES, archive_problem
from firefliesclearer.core.manifest import Manifest
from firefliesclearer.infra.fs import sha256_file
from firefliesclearer.ports.file_durability import FileDurability

_POLL_SECONDS = 5.0


@dataclass(slots=True)
class MoveReport:
    copied: int = 0
    already_there: int = 0
    removed: int = 0
    not_uploaded: list[Path] = field(default_factory=list)
    failures: list[tuple[Path, str]] = field(default_factory=list)


def meeting_folders(root: Path) -> Iterator[Path]:
    """Yield ``<root>/archive/YYYY/MM/<meeting>`` folders, oldest first."""
    yield from sorted(p for p in (root / "archive").glob("*/*/*") if p.is_dir())


def move_archive(
    *,
    source_root: Path,
    target_root: Path,
    staging_dir: Path,
    manifest: Manifest,
    durability: FileDurability,
    delete_source: bool,
    upload_timeout_seconds: float,
    on_progress: Callable[[str], None] = lambda _: None,
    sleep: Callable[[float], None] = time.sleep,
) -> MoveReport:
    source_root, target_root = source_root.resolve(), target_root.resolve()
    if source_root == target_root:
        raise ValueError("source and target are the same folder")
    report = MoveReport()
    verified: list[tuple[Path, Path]] = []
    folders = list(meeting_folders(source_root))
    for number, source in enumerate(folders, start=1):
        target = target_root / source.relative_to(source_root)
        try:
            if _is_leftover(source, target, manifest):
                report.already_there += 1
                verified.append((source, target))
                continue
            problem = _problem(source, source, manifest)
            if problem is not None:
                report.failures.append((source, problem))
                continue
            if _copy_folder(source, target, staging_dir):
                report.copied += 1
            else:
                report.already_there += 1
            manifest.set_archive_path(_meeting_id(source), str(target))
        except OSError as e:
            report.failures.append((source, str(e)))
            continue
        verified.append((source, target))
        if number % 25 == 0 or number == len(folders):
            on_progress(f"copied and compared {number}/{len(folders)}")

    if not delete_source:
        return report

    waited = 0.0
    for source, target in verified:
        try:
            names = (*REQUIRED_FILES, *(p.name for p in source.iterdir()))
            copies = [target / name for name in names]
            while waited < upload_timeout_seconds and not all(map(durability.is_durable, copies)):
                sleep(_POLL_SECONDS)
                waited += _POLL_SECONDS
            if not all(map(durability.is_durable, copies)):
                report.not_uploaded.append(source)
                continue
            # Both sides may have changed during the upload.
            if _problem(target, source, manifest) or not _same_files(source, target):
                report.failures.append((source, "source and copy differ, nothing removed"))
                continue
            for file in list(source.iterdir()):
                file.unlink()
            for folder in (source, source.parent, source.parent.parent):
                if any(folder.iterdir()):
                    break
                folder.rmdir()
        except OSError as e:
            report.failures.append((source, str(e)))
            continue
        report.removed += 1
        if report.removed % 25 == 0:
            on_progress(f"removed {report.removed}/{len(verified)} local folders")
    return report


def _meeting_id(folder: Path) -> str:
    return folder.name.rsplit("_", 1)[-1]


def _problem(folder: Path, source: Path, manifest: Manifest) -> str | None:
    """Check *folder* against the checksums recorded for the *source* meeting."""
    if any(not p.is_file() for p in source.iterdir()):
        return "contains an unexpected subfolder"
    record = manifest.get(_meeting_id(source))
    if record is None:
        return "meeting is not in the manifest"
    return archive_problem(
        folder,
        {
            "audio": record.audio_sha256,
            "summary": record.summary_sha256,
            "transcript": record.transcript_sha256,
        },
    )


def _same_files(source: Path, target: Path) -> bool:
    """True if every file in *source* has an identical, separate copy in *target*.

    A link back to the source is not a copy: removing the source would break it.
    """
    return all(
        (target / p.name).is_file()
        and not p.samefile(target / p.name)
        and sha256_file(p) == sha256_file(target / p.name)
        for p in source.iterdir()
    )


def _is_leftover(source: Path, target: Path, manifest: Manifest) -> bool:
    """True if an earlier run was interrupted while removing *source*."""
    if all((source / name).exists() for name in REQUIRED_FILES):
        return False
    return _problem(target, source, manifest) is None and _same_files(source, target)


def _copy_folder(source: Path, target: Path, staging_dir: Path) -> bool:
    """Copy missing files and compare all of them. True if anything was copied."""
    target.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)
    if staging_dir.stat().st_dev != target.stat().st_dev:
        # os.replace is atomic only within one volume.
        staging_dir = target.parent
    copied = False
    for file in sorted(source.iterdir()):
        destination = target / file.name
        checksum = sha256_file(file)
        if not destination.exists():
            with tempfile.TemporaryDirectory(dir=staging_dir) as tmp:
                partial = Path(tmp) / file.name
                shutil.copy2(file, partial)
                if sha256_file(partial) != checksum:
                    raise OSError(f"{file.name}: copy differs from the source")
                os.replace(partial, destination)
            copied = True
        if sha256_file(destination) != checksum:
            raise OSError(f"{file.name}: a different file already exists at the target")
    return copied
