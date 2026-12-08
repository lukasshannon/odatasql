"""Compare relational schemas produced from metadata, captures, or recipes."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.storage.columns import q


def schema_entries(source: Path, temporary_recipe: Path) -> dict[str, dict]:
    """Measure physical differences using SQLite's schema catalog."""
    recipe = source if (source / "schema.sql").is_file() else temporary_recipe
    if recipe == temporary_recipe:
        compile_recipe(source, recipe)
    sql = (recipe / "schema.sql").read_bytes()
    mapping = json.loads((recipe / "mapping.json").read_bytes())
    if mapping.get("schema_sql_sha256") != hashlib.sha256(sql).hexdigest():
        raise ValueError("Schema SQL differs from its recipe mapping.")
    with closing(sqlite3.connect(":memory:")) as db:
        db.set_authorizer(schema_authorizer)
        db.executescript(sql.decode("utf8"))
        tables = {
            name: strict
            for name, strict in db.execute(
                "SELECT name, strict FROM pragma_table_list WHERE schema='main' AND type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        }
        columns = {}
        relationships = {}
        for table in tables:
            for _, name, kind, notnull, default, primary, generation in db.execute(
                f"PRAGMA table_xinfo({q(table)})"
            ):
                columns[table, name] = {
                    "table": table,
                    "column": name,
                    "type": kind,
                    "required": bool(notnull),
                    "default": default,
                    "key_position": primary,
                    "generation": generation,
                }
            grouped: dict[int, dict] = {}
            for fk, _, parent, child_col, parent_col, update, delete, match in db.execute(
                f"PRAGMA foreign_key_list({q(table)})"
            ):
                entry = grouped.setdefault(
                    fk,
                    {
                        "dependent": table,
                        "principal": parent,
                        "columns": [],
                        "on_update": update,
                        "on_delete": delete,
                        "match": match,
                    },
                )
                entry["columns"].append([child_col, parent_col])
            for entry in grouped.values():
                # SQLite's numeric FK IDs are declaration-order dependent.
                relationships[json.dumps(entry, sort_keys=True)] = entry
    return {
        "tables": {
            name: {"table": name, "strict": bool(strict)} for name, strict in tables.items()
        },
        "columns": columns,
        "foreign_keys": relationships,
        "relationships": {entry["id"]: entry for entry in mapping["relationships"]},
    }


def schema_authorizer(
    action: int,
    argument: str | None,
    detail: str | None,
    database: str | None,
    origin: str | None,
) -> int:
    """Keep recipe inspection from opening or writing other databases."""
    if action in {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH} or (
        action == sqlite3.SQLITE_FUNCTION and detail == "load_extension"
    ):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def compare(left: Path, right: Path) -> dict:
    """Return items unique to either schema and declarations that changed in place."""
    with tempfile.TemporaryDirectory(prefix="odatasql-diff-") as work:
        base = Path(work)
        tables_a = schema_entries(left, base / "left")
        tables_b = schema_entries(right, base / "right")
    result = {}
    for kind in tables_a:
        a, b = tables_a[kind], tables_b[kind]
        result[kind] = {
            "only_left": [a[key] for key in sorted(a.keys() - b.keys())],
            "only_right": [b[key] for key in sorted(b.keys() - a.keys())],
            "changed": [
                {"left": a[key], "right": b[key]}
                for key in sorted(a.keys() & b.keys())
                if a[key] != b[key]
            ],
        }
    return result


def main(argv: Sequence[str] | None = None) -> None:
    """Print a JSON comparison of two local models or recipes."""
    parser = argparse.ArgumentParser(prog="odatasql diff", description=main.__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    args = parser.parse_args(argv)
    try:
        result = compare(args.left, args.right)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f"Schema comparison failed: {exc}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
