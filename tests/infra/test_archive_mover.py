"""Tests for move_archive."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from firefliesclearer.core.archiver import Archiver
from firefliesclearer.core.manifest import Manifest
from firefliesclearer.core.models import ArtifactBundle, Meeting, MeetingState
from firefliesclearer.infra import archive_mover
from firefliesclearer.infra.archive_mover import MoveReport, move_archive

NOW = datetime(2026, 12, 29, tzinfo=UTC)


class Uploaded:
    def __init__(self, missing: str = "") -> None:
        self.missing = missing

    def is_durable(self, path: Path) -> bool:
        return path.exists() and not (self.missing and self.missing in str(path))


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.source = tmp_path / "local"
        self.target = tmp_path / "cloud"
        self.manifest = Manifest.open(self.source / "manifest.db")
        self.folders = [self._add("m1", 10), self._add("m2", 11)]

    def _add(self, mid: str, month: int) -> Path:
        meeting = Meeting(mid, "Title", datetime(2026, month, 1, tzinfo=UTC), 1.0, "a@x.com", 1)
        result = Archiver(archive_root=self.source).archive(
            meeting=meeting,
            bundle=ArtifactBundle(audio_bytes=mid.encode(), transcript_markdown="t"),
            summary_pdf=b"pdf",
        )
        self.manifest.register(meeting, at=NOW)
        self.manifest.transition(
            mid,
            to=MeetingState.ARCHIVED,
            at=NOW,
            archive_path=str(result.archive_dir),
            sha256s=result.sha256s,
        )
        return result.archive_dir

    def move(self, *, delete: bool = True, durability: Uploaded | None = None) -> MoveReport:
        return move_archive(
            source_root=self.source,
            target_root=self.target,
            staging_dir=self.source / "staging",
            manifest=self.manifest,
            durability=durability or Uploaded(),
            delete_source=delete,
            upload_timeout_seconds=10,
            sleep=lambda _: None,
        )

    def copy_of(self, folder: Path) -> Path:
        return self.target.resolve() / folder.relative_to(self.source)


def test_copies_updates_manifest_and_removes_source(tmp_path):
    env = Env(tmp_path)
    report = env.move()
    assert (report.copied, report.removed, report.failures) == (2, 2, [])
    for mid, folder in zip(("m1", "m2"), env.folders, strict=True):
        assert not folder.exists()
        record = env.manifest.get(mid)
        assert record is not None and record.archive_path == str(env.copy_of(folder))
        assert (env.copy_of(folder) / "audio.mp3").read_bytes() == mid.encode()
    assert (env.source / "manifest.db").exists()


def test_without_delete_source_keeps_everything_and_rerun_is_idempotent(tmp_path):
    env = Env(tmp_path)
    assert env.move(delete=False).copied == 2
    assert all(f.exists() for f in env.folders)
    second = env.move()
    assert (second.copied, second.already_there, second.removed) == (0, 2, 2)


def test_not_uploaded_copy_keeps_the_source(tmp_path):
    env = Env(tmp_path)
    report = env.move(durability=Uploaded(missing="m1"))
    assert env.folders[0].exists() and not env.folders[1].exists()
    assert len(report.not_uploaded) == 1


def test_damaged_source_is_reported_and_left_alone(tmp_path):
    env = Env(tmp_path)
    (env.folders[0] / "audio.mp3").write_bytes(b"damaged")
    report = env.move()
    assert "checksum" in report.failures[0][1]
    assert env.folders[0].exists() and not env.copy_of(env.folders[0]).exists()


def test_different_file_at_target_is_never_overwritten(tmp_path):
    env = Env(tmp_path)
    clash = env.copy_of(env.folders[0])
    clash.mkdir(parents=True)
    (clash / "audio.mp3").write_bytes(b"something else")
    report = env.move()
    assert len(report.failures) == 1 and env.folders[0].exists()
    assert (clash / "audio.mp3").read_bytes() == b"something else"


def test_file_added_to_source_during_the_move_blocks_removal(tmp_path):
    env = Env(tmp_path)

    class AddsFile(Uploaded):
        def is_durable(self, path: Path) -> bool:
            (env.folders[0] / "notes.txt").write_text("mine")
            return True

    report = env.move(durability=AddsFile())
    assert (env.folders[0] / "audio.mp3").exists()
    assert "differ" in report.failures[0][1]


def test_unknown_meeting_and_subfolder_are_left_alone(tmp_path):
    env = Env(tmp_path)
    stranger = env.folders[0].parent / "2026-10-01_x_unknown"
    stranger.mkdir()
    (env.folders[1] / "extra").mkdir()
    report = env.move()
    assert len(report.failures) == 2
    assert stranger.exists() and env.folders[1].exists()


def test_interrupted_copy_leaves_no_partial_file(tmp_path, monkeypatch):
    env = Env(tmp_path)

    def broken_copy(src, dst):
        Path(dst).write_bytes(b"half")
        raise OSError("disk full")

    monkeypatch.setattr(archive_mover.shutil, "copy2", broken_copy)
    report = env.move()
    assert len(report.failures) == 2 and all(f.exists() for f in env.folders)
    assert not [p for p in env.target.rglob("*") if p.is_file()]


def test_same_folder_is_rejected(tmp_path):
    env = Env(tmp_path)
    env.target = env.source
    with pytest.raises(ValueError):
        env.move()


def test_interrupted_removal_is_finished_by_the_next_run(tmp_path):
    env = Env(tmp_path)
    env.move(delete=False)
    (env.folders[0] / "audio.mp3").unlink()
    report = env.move()
    assert (report.removed, report.failures) == (2, [])
    assert not env.folders[0].exists()


def test_copy_changed_in_the_cloud_blocks_removal(tmp_path):
    env = Env(tmp_path)
    copy = env.copy_of(env.folders[0]) / "audio.mp3"

    class ChangesCopy(Uploaded):
        def is_durable(self, path: Path) -> bool:
            copy.write_bytes(b"changed elsewhere")
            return True

    report = env.move(durability=ChangesCopy())
    assert env.folders[0].exists() and len(report.failures) == 1


def test_extra_file_not_uploaded_keeps_the_source(tmp_path):
    env = Env(tmp_path)
    (env.folders[0] / "notes.txt").write_text("mine")
    report = env.move(durability=Uploaded(missing="notes.txt"))
    assert (env.folders[0] / "notes.txt").exists() and len(report.not_uploaded) == 1


def test_unreadable_copy_does_not_stop_the_rest(tmp_path):
    env = Env(tmp_path)

    class Locked(Uploaded):
        def is_durable(self, path: Path) -> bool:
            if "m1" in str(path):
                raise PermissionError("locked")
            return True

    report = env.move(durability=Locked())
    assert (report.removed, len(report.failures)) == (1, 1) and env.folders[0].exists()


def test_link_to_the_source_is_not_a_copy(tmp_path):
    env = Env(tmp_path)
    target = env.copy_of(env.folders[0])
    target.mkdir(parents=True)
    for file in env.folders[0].iterdir():
        (target / file.name).hardlink_to(file)
    report = env.move()
    assert env.folders[0].exists() and len(report.failures) == 1
