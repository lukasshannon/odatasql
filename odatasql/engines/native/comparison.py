"""Compare complete typed snapshots through a temporary disk index."""

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

from odatasql import edm


def difference(column: dict, expected: str | None, actual: str | None) -> str:
    """Classify non-equivalent cells without including either value."""
    if expected is None or actual is None:
        return "null_or_empty" if "" in (expected, actual) else "null"
    primitive = column["primitive"]
    if primitive == "Edm.DateTimeOffset" and (
        column["type"].startswith("datetimeoffset")
        or column["type"].endswith("WITH TIME ZONE")
        or "offset_column" in column
    ):
        if edm.DateTimeOffset.instant(expected) == edm.DateTimeOffset.instant(actual):
            return "offset"
        return "timestamp"
    if primitive == "Edm.String":
        return "padding" if expected.rstrip(" ") == actual.rstrip(" ") else "text"
    if primitive in ("Edm.Binary", "Edm.Stream"):
        return "binary"
    if primitive in ("Edm.Decimal", "Edm.Single", "Edm.Double"):
        return "numeric"
    return "value"


def compare(
    plan: dict,
    directory: Path,
    result: dict,
    read_rows: Callable[[str, dict], Iterator[dict]],
    canonical: Callable[[str | None, dict], str | None],
) -> dict:
    """Detect changed, missing and extra rows without logging any record values."""

    def key_of(table: dict, values: dict) -> str:
        """Build an exact composite comparison key confined to the temporary index."""
        return json.dumps([canonical(values[k], table["columns"][k]) for k in table["key"]])

    with closing(sqlite3.connect("")) as db:
        db.execute("CREATE TABLE expected(t TEXT,k TEXT,v TEXT,PRIMARY KEY(t,k)) WITHOUT ROWID")
        with (directory / "values.jsonl").open(encoding="utf8") as data:
            for line in data:
                name, values = json.loads(line)
                db.execute(
                    "INSERT INTO expected VALUES(?,?,?)",
                    (name, key_of(plan["tables"][name], values), json.dumps(values)),
                )
        for name, table in plan["tables"].items():
            columns = table["columns"]
            failures: Counter[str] = Counter()
            equivalent: Counter[str] = Counter()
            kinds: dict[str, Counter[str]] = defaultdict(Counter)
            count = unexpected = checked = 0
            for values in read_rows(name, columns):
                count += 1
                key = key_of(table, values)
                match = db.execute(
                    "DELETE FROM expected WHERE t=? AND k=? RETURNING v", (name, key)
                ).fetchone()
                if not match:
                    unexpected += 1
                    continue
                expected = json.loads(match[0])
                for col, actual in values.items():
                    checked += 1
                    original = expected[col]
                    if actual == original:
                        continue
                    if canonical(actual, columns[col]) == canonical(original, columns[col]):
                        equivalent[col] += 1
                    else:
                        failures[col] += 1
                        kinds[col][difference(columns[col], original, actual)] += 1
            missing = db.execute("SELECT count(*) FROM expected WHERE t=?", (name,)).fetchone()[0]
            if failures or missing or unexpected or table["rows"] != count:
                result["passed"] = False
            result["tables"][name] = {
                "expected": table["rows"],
                "actual": count,
                "cells_checked": checked,
                "missing": missing,
                "unexpected": unexpected,
                "mismatches": dict(failures),
                "mismatch_kinds": dict(kinds),
                "equivalent_spelling": dict(equivalent),
            }
    return result
