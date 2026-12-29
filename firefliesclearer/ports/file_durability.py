"""FileDurability port: is a file safely stored beyond this disk?"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class FileDurability(Protocol):
    def is_durable(self, path: Path) -> bool: ...


class LocalDiskDurability:
    """Used when no cloud copy is required: being on disk is enough."""

    def is_durable(self, path: Path) -> bool:
        return path.exists()
