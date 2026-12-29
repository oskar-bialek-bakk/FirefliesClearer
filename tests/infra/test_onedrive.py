"""Tests for the OneDrive upload-state probe."""

from __future__ import annotations

import sys

import pytest

from firefliesclearer.infra.onedrive import OneDriveDurability
from firefliesclearer.ports.file_durability import LocalDiskDurability


def test_file_outside_onedrive_is_not_durable(tmp_path):
    file = tmp_path / "a.txt"
    file.write_text("x")
    assert OneDriveDurability().is_durable(file) is False
    assert OneDriveDurability().is_durable(tmp_path / "missing") is False


@pytest.mark.skipif(sys.platform == "win32", reason="covers the non-Windows branch")
def test_other_platforms_report_not_durable(tmp_path):
    assert OneDriveDurability().is_durable(tmp_path) is False


def test_local_disk_durability_needs_the_file(tmp_path):
    assert LocalDiskDurability().is_durable(tmp_path) is True
    assert LocalDiskDurability().is_durable(tmp_path / "missing") is False
