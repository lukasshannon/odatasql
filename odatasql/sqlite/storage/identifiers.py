"""Allocate physical SQLite identifiers while preserving CSDL names in the mapping."""

from __future__ import annotations

from collections.abc import Iterable

_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class SqlNames:
    """Reserve names in one SQLite namespace using its ASCII-only case folding."""

    def __init__(self, occupied: Iterable[str] = ()) -> None:
        self._used = {name.translate(_ASCII_FOLD) for name in occupied}

    def claim(self, preferred: str) -> str:
        """Reserve a spelling, suffixing collisions within this SQLite namespace."""
        name = preferred
        suffix = 2
        while (folded := name.translate(_ASCII_FOLD)) in self._used:
            # @ cannot occur in a CSDL identifier.
            name = f"{preferred}@{suffix}"
            suffix += 1
        self._used.add(folded)
        return name

    def table(self, preferred: str) -> str:
        """Allocate a table name outside SQLite's reserved system prefix."""
        if preferred.translate(_ASCII_FOLD).startswith("sqlite_"):
            preferred = "@table/" + preferred
        return self.claim(preferred)
