"""Filesystem operations shared by capture and recipe publication."""

import time
from pathlib import Path


def rename_directory(source: Path, destination: Path) -> None:
    """Allow brief Windows directory locks to clear during publication."""
    for delay in (0.02, 0.05, 0.1, 0.2, 0.4):
        try:
            source.rename(destination)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    source.rename(destination)
