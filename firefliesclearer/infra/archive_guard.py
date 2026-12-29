"""Last check before an archived meeting is deleted from Fireflies."""

from __future__ import annotations

from pathlib import Path

from firefliesclearer.core.archiver import REQUIRED_FILES, archive_problem
from firefliesclearer.core.manifest import MeetingRecord
from firefliesclearer.ports.file_durability import FileDurability


class ArchiveGuard:
    """Returns why a record must not be deleted, or None when it is safe."""

    def __init__(self, durability: FileDurability) -> None:
        self._durability = durability

    def is_uploaded(self, record: MeetingRecord) -> bool:
        if not record.archive_path:
            return False
        folder = Path(record.archive_path)
        try:
            return all(self._durability.is_durable(folder / name) for name in REQUIRED_FILES)
        except OSError:
            return False

    def damage(self, record: MeetingRecord) -> str | None:
        if not record.archive_path:
            return "no archive recorded"
        try:
            return archive_problem(
                Path(record.archive_path),
                {
                    "audio": record.audio_sha256,
                    "summary": record.summary_sha256,
                    "transcript": record.transcript_sha256,
                },
            )
        except OSError as e:
            return f"cannot read the archive: {e}"

    def __call__(self, record: MeetingRecord) -> str | None:
        if not self.is_uploaded(record):
            # Checked first: hashing every waiting archive would be slow.
            return "the archive is missing or not uploaded to OneDrive yet"
        return self.damage(record)
