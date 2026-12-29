"""Archiver: atomic per-meeting writes, verification, drift detection."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from firefliesclearer.core.models import ArtifactBundle, Meeting
from firefliesclearer.infra.fs import canonical_meeting_dir, sha256_file

REQUIRED_FILES = ("audio.mp3", "summary.pdf", "transcript.md", "metadata.json")


class ArchiveDriftError(Exception):
    """Existing canonical directory present but not produced by us."""


class ArchiveVerificationError(Exception):
    """Raised when a verification target is invalid (e.g., missing dir)."""


def archive_problem(archive_dir: Path, expected: Mapping[str, str | None]) -> str | None:
    """Re-verify an archive on disk; return what is wrong, or None when intact.

    *expected* maps ``audio`` / ``summary`` / ``transcript`` to recorded sha256s.
    """
    for name in REQUIRED_FILES:
        file = archive_dir / name
        if not file.is_file() or file.stat().st_size == 0:
            return f"{name} is missing or empty"
        kind = name.split(".")[0]
        if kind in expected and sha256_file(file) != expected[kind]:
            return f"{name} does not match its recorded checksum"
    return None


@dataclass(frozen=True, slots=True)
class ArchiveResult:
    archive_dir: Path
    sha256s: dict[str, str]
    skipped: bool = False


class Archiver:
    """Writes meeting artifacts to a canonical archive directory atomically.

    Helper writers are regular instance methods (not staticmethods) so tests
    can patch them per-instance via ``monkeypatch.setattr(archiver, ...)``.
    """

    def __init__(self, *, archive_root: Path, staging_root: Path | None = None) -> None:
        self._root = archive_root
        self._staging_root = staging_root

    def archive(
        self,
        *,
        meeting: Meeting,
        bundle: ArtifactBundle,
        summary_pdf: bytes,
        allow_known: bool = False,
    ) -> ArchiveResult:
        target = canonical_meeting_dir(
            archive_root=self._root,
            meeting_id=meeting.meeting_id,
            title=meeting.title,
            meeting_date=meeting.meeting_date,
        )
        if target.exists():
            if allow_known and self.verify(target):
                return ArchiveResult(
                    archive_dir=target,
                    sha256s=self._hash_existing(target),
                    skipped=True,
                )
            raise ArchiveDriftError(f"Canonical dir already exists: {target}")

        target.parent.mkdir(parents=True, exist_ok=True)
        staging = self._staging_dir(target.parent)
        with tempfile.TemporaryDirectory(prefix=f"{meeting.meeting_id}.", dir=staging) as tmpdir:
            tmp_path = Path(tmpdir)
            self._write_audio(tmp_path, bundle)
            self._write_summary(tmp_path, summary_pdf)
            self._write_transcript(tmp_path, bundle)
            self._write_metadata(tmp_path, meeting, bundle)
            shas = {
                "audio": sha256_file(tmp_path / "audio.mp3"),
                "summary": sha256_file(tmp_path / "summary.pdf"),
                "transcript": sha256_file(tmp_path / "transcript.md"),
            }
            os.rename(tmp_path, target)
        return ArchiveResult(archive_dir=target, sha256s=shas)

    def _staging_dir(self, target_parent: Path) -> Path:
        """Staging must share a volume with the target, so the rename is atomic."""
        if self._staging_root is None:
            return target_parent
        self._staging_root.mkdir(parents=True, exist_ok=True)
        if self._staging_root.stat().st_dev != target_parent.stat().st_dev:
            return target_parent
        return self._staging_root

    def verify(self, archive_dir: Path) -> bool:
        if not archive_dir.exists():
            raise ArchiveVerificationError(f"Archive dir missing: {archive_dir}")
        for name in REQUIRED_FILES:
            f = archive_dir / name
            if not f.exists() or f.stat().st_size == 0:
                return False
        return True

    @staticmethod
    def _hash_existing(archive_dir: Path) -> dict[str, str]:
        """Compute sha256s for an already-on-disk archive (the resume path)."""
        return {
            "audio": sha256_file(archive_dir / "audio.mp3"),
            "summary": sha256_file(archive_dir / "summary.pdf"),
            "transcript": sha256_file(archive_dir / "transcript.md"),
        }

    def _write_audio(self, tmp: Path, bundle: ArtifactBundle) -> None:
        if bundle.audio_bytes is None:
            raise ValueError("audio_bytes required")
        (tmp / "audio.mp3").write_bytes(bundle.audio_bytes)

    def _write_summary(self, tmp: Path, summary_pdf: bytes) -> None:
        if not summary_pdf:
            raise ValueError("summary_pdf required")
        (tmp / "summary.pdf").write_bytes(summary_pdf)

    def _write_transcript(self, tmp: Path, bundle: ArtifactBundle) -> None:
        if bundle.transcript_markdown is None:
            raise ValueError("transcript_markdown required")
        (tmp / "transcript.md").write_text(bundle.transcript_markdown, encoding="utf-8")

    def _write_metadata(self, tmp: Path, meeting: Meeting, bundle: ArtifactBundle) -> None:
        meta = {
            "meeting_id": meeting.meeting_id,
            "title": meeting.title,
            "meeting_date": meeting.meeting_date.isoformat(),
            "duration_minutes": meeting.duration_minutes,
            "host_email": meeting.host_email,
            "participant_count": meeting.participant_count,
            "tags": list(meeting.tags),
            **bundle.metadata,
        }
        (tmp / "metadata.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
