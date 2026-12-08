"""Population reporting, foreign-key repair, and output publication."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from odatasql.sqlite.storage.columns import q


def repair_references(db: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Clear nullable foreign keys or delete their rows until every reference resolves."""
    repairs: dict[str, dict[str, int]] = {}
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
    columns = {
        table: {row[1]: row for row in db.execute(f"PRAGMA table_info({q(table)})")}
        for table in tables
    }
    initial = {
        table: db.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0] for table in tables
    }
    while violations := db.execute("PRAGMA foreign_key_check").fetchall():
        changed = False
        for table, parent, foreign_key in sorted({(t, p, k) for t, _, p, k in violations}):
            pairs = [
                (child, target)
                for fk, _, _, child, target, *_ in db.execute(
                    f"PRAGMA foreign_key_list({q(table)})"
                )
                if fk == foreign_key
            ]
            local = [child for child, _ in pairs]
            if any(target is None for _, target in pairs):
                keys = sorted(
                    (row for row in columns[parent].values() if row[5]), key=lambda row: row[5]
                )
                pairs = list(zip(local, (row[1] for row in keys), strict=True))
            nonnull = " AND ".join(f"child.{q(column)} IS NOT NULL" for column in local)
            match = " AND ".join(
                f"parent.{q(target)} = +child.{q(child)}" for child, target in pairs
            )
            where = f"{nonnull} AND NOT EXISTS (SELECT 1 FROM {q(parent)} AS parent WHERE {match})"
            if all(
                not columns[table][column][3] and not columns[table][column][5] for column in local
            ):
                assignments = ", ".join(f"{q(column)} = NULL" for column in local)
                cursor = db.execute(f"UPDATE {q(table)} AS child SET {assignments} WHERE {where}")
                if cursor.rowcount:
                    counts = repairs.setdefault(table, {"cleared": 0, "dropped": 0})
                    counts["cleared"] += cursor.rowcount
            else:
                cursor = db.execute(f"DELETE FROM {q(table)} AS child WHERE {where}")
            changed |= cursor.rowcount > 0
        if not changed:
            raise ValueError("Could not repair the remaining foreign-key violations.")
    for table, previous_rows in initial.items():
        remaining = db.execute(f"SELECT count(*) FROM {q(table)}").fetchone()[0]
        if previous_rows != remaining:
            repairs.setdefault(table, {"cleared": 0, "dropped": 0})["dropped"] = (
                previous_rows - remaining
            )
    return repairs


def publish_population(database: Path, out: Path, report: dict, *, replace: bool) -> None:
    """Publish an intact database and report, retaining the previous database on replacement."""
    report_path = out.with_name(out.name + ".report.json")
    report_tmp = database.with_suffix(".report.json")
    report_tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
    previous = out.with_name(out.name + ".previous")
    lock = out.with_name(out.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)
    old = database.with_suffix(".previous")
    try:
        if out.is_symlink() or out.exists() and (not replace or not out.is_file()):
            raise ValueError(
                "Choose a new SQLite output file or use --replace with an existing file."
            )
        replacing = replace and out.exists()
        if replacing:
            if any(
                out.with_name(out.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
            ):
                raise ValueError("Close the existing SQLite database before replacing it.")
            os.link(out, old)
            os.replace(old, previous)
            os.replace(database, out)
        else:
            os.link(database, out)
        try:
            os.replace(report_tmp, report_path)
        except OSError:
            if replacing:
                os.link(previous, old)
                os.replace(old, out)
            else:
                out.unlink()
            raise
    finally:
        lock.unlink()
