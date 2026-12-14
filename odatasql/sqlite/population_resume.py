"""Store population checkpoints in the same transaction as staged entity rows."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from odatasql.provenance.evidence import known_signals
from odatasql.sqlite.storage.columns import q

STATE = q("@population/checkpoint")
BLOB_MARKER = "\0odatasql-blob"


def resume_path(out: Path) -> Path:
    """Name the staging database next to its intended output."""
    return out.with_name(out.name + ".resume.sqlite3")


def lease_path(out: Path) -> Path:
    """Name the reusable transaction lock for a staging database."""
    return out.with_name(out.name + ".resume.lock")


@contextmanager
def population_lease(out: Path) -> Iterator[None]:
    """Exclude concurrent resumptions, releasing the lock even on process exit."""
    path = lease_path(out)
    if path.is_symlink():
        raise ValueError("The resume lock must be a regular file.")
    with closing(sqlite3.connect(path, timeout=0)) as db:
        try:
            db.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ValueError("Another population is using this resume checkpoint.") from None
            raise
        yield


def fingerprint(inputs: dict) -> str:
    """Hash recipe and read options without persisting their values."""
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode("utf-8")).hexdigest()


def merge_checkpoint_metrics(previous: dict, current: dict) -> dict:
    """Carry committed request measurements into the next invocation's report."""
    if not previous:
        return current
    old, new = previous["timing"], current["timing"]
    result: dict = {
        "timing": {key: old.get(key, 0) + value for key, value in new.items() if key != "sets"}
    }
    old_sets, new_sets = old["sets"], new["sets"]
    result["timing"]["sets"] = {
        name: {
            key: old_sets.get(name, {}).get(key, 0) + new_sets.get(name, {}).get(key, 0)
            for key in (
                "duration_seconds",
                "pacing_seconds",
                "retry_wait_seconds",
                "response_seconds",
            )
        }
        for name in dict.fromkeys([*old_sets, *new_sets])
    }
    result["signals"] = sorted(
        known_signals(previous.get("signals")) | known_signals(current.get("signals"))
    )
    if "service_errors" in current:
        result["service_errors"] = previous.get("service_errors", []) + current["service_errors"]
    return result


def encode_snapshot(value: Any) -> dict[str, str]:
    """Serialize SQLite BLOB bindings without any executable object format."""
    if isinstance(value, bytes):
        return {BLOB_MARKER: value.hex()}
    raise TypeError(f"Unsupported resume binding type: {type(value).__name__}.")


def decode_snapshot(value: dict) -> dict | bytes:
    """Restore BLOB bindings written by encode_snapshot."""
    return bytes.fromhex(value[BLOB_MARKER]) if value.keys() == {BLOB_MARKER} else value


class PopulationCheckpoint:
    """Read and write the private checkpoint inside its staging SQLite database."""

    def __init__(self, db: sqlite3.Connection, signature: str, sql: str) -> None:
        self.db = db
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchone():
            recipe = sql.rstrip()
            if not recipe.endswith("COMMIT;"):
                raise ValueError("Expected a transactional SQL recipe.")
            with db:
                db.executescript(
                    f"{recipe.removesuffix('COMMIT;')}\nCREATE TABLE {STATE} "
                    "(name TEXT PRIMARY KEY, payload TEXT NOT NULL) WITHOUT ROWID;"
                )
                self.write("signature", signature)
        try:
            existing = self.read("signature")
        except (sqlite3.Error, ValueError):
            raise ValueError("This file is not a valid population checkpoint.") from None
        if existing != signature:
            raise ValueError("Resume checkpoint does not match the metadata or population options.")

    def read(self, name: str) -> Any:
        """Read a state entry when it has been committed."""
        row = self.db.execute(f"SELECT payload FROM {STATE} WHERE name = ?", (name,)).fetchone()
        return json.loads(row[0], object_hook=decode_snapshot) if row else None

    def write(self, name: str, value: Any) -> None:
        """Write a state entry in the caller's current entity-set transaction."""
        self.db.execute(
            f"INSERT INTO {STATE} VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET payload=excluded.payload",
            (name, json.dumps(value, default=encode_snapshot)),
        )

    def read_relationships(self) -> tuple[dict, dict, list[dict]] | None:
        """Restore the expansion results and unresolved evidence before reading more sets."""
        snapshot = self.read("relationships")
        if snapshot is None:
            return None
        inferred, observed, unresolved = snapshot
        return (
            {
                table: {tuple(key): values for key, values in rows}
                for table, rows in inferred.items()
            },
            {table: {tuple(key) for key in rows} for table, rows in observed.items()},
            unresolved,
        )

    def write_relationships(self, inferred: dict, observed: dict, unresolved: list[dict]) -> None:
        """Checkpoint the completed relationship reads once before any entity-set load."""
        self.write(
            "relationships",
            [
                {table: list(rows.items()) for table, rows in inferred.items()},
                {table: list(rows) for table, rows in observed.items()},
                unresolved,
            ],
        )

    @staticmethod
    def remove_state(db: sqlite3.Connection) -> None:
        """Remove the checkpoint table from a private copy before publication."""
        db.execute(f"DROP TABLE main.{STATE}")
