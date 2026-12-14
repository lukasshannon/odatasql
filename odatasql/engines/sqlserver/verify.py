"""Compare the SQL Server catalog and every loaded cell with the extracted snapshot."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

from odatasql import edm
from odatasql.provenance.behavior import replay

from .profile import SQLServerProfile, quote
from .values import TEMPORAL

COLUMNS = """SELECT t.name,c.name,ty.name,c.max_length,c.precision,c.scale,c.is_nullable,c.is_identity
FROM sys.tables t JOIN sys.columns c ON c.object_id=t.object_id
JOIN sys.types ty ON c.user_type_id=ty.user_type_id WHERE SCHEMA_NAME(t.schema_id)=?
ORDER BY t.name,c.column_id"""
KEYS = """SELECT t.name,c.name FROM sys.tables t JOIN sys.indexes i ON t.object_id=i.object_id
JOIN sys.index_columns k ON k.object_id=t.object_id AND k.index_id=i.index_id
JOIN sys.columns c ON c.object_id=t.object_id AND c.column_id=k.column_id
WHERE i.is_primary_key=1 AND SCHEMA_NAME(t.schema_id)=? ORDER BY t.name,k.key_ordinal"""
FOREIGN = """SELECT t.name,f.object_id,p.name,c.name,r.name,f.is_disabled,f.is_not_trusted,
SCHEMA_NAME(p.schema_id),f.delete_referential_action,f.update_referential_action
FROM sys.foreign_keys f JOIN sys.foreign_key_columns k ON f.object_id=k.constraint_object_id
JOIN sys.tables t ON t.object_id=f.parent_object_id JOIN sys.tables p ON p.object_id=f.referenced_object_id
JOIN sys.columns c ON c.object_id=t.object_id AND c.column_id=k.parent_column_id
JOIN sys.columns r ON r.object_id=p.object_id AND r.column_id=k.referenced_column_id
WHERE SCHEMA_NAME(t.schema_id)=? ORDER BY f.object_id,k.constraint_column_id"""


def sql_type(kind: str, width: int, precision: int, scale: int) -> str:
    """Reconstruct the catalog type with length in declared units."""
    if kind in ("nvarchar", "nchar", "binary", "varbinary"):
        return f"{kind}({'max' if width==-1 else width//2 if kind.startswith('n') else width})"
    if kind in ("time", "datetime2", "datetimeoffset"):
        return f"{kind}({scale})"
    if kind == "decimal":
        return f"decimal({precision},{scale})"
    if kind == "float":
        return f"float({precision})"
    return kind


def structure(cursor: Any, plan: dict) -> list[str]:
    """Check table membership, physical column domains, ordered keys and trusted FK pairs."""
    schema = plan["schema"]
    actual: dict[str, dict] = defaultdict(dict)
    for table, col, kind, width, p, s, null, identity in cursor.execute(COLUMNS, schema):
        actual[table][col] = (sql_type(kind, width, p, s), bool(null), bool(identity))
    keys: dict[str, list] = defaultdict(list)
    for table, col in cursor.execute(KEYS, schema):
        keys[table].append(col)
    links: dict[str, dict] = defaultdict(dict)
    issues = []
    for (
        table,
        num,
        target,
        child,
        parent,
        disabled,
        untrusted,
        owner,
        delete,
        update,
    ) in cursor.execute(FOREIGN, schema):
        if disabled or untrusted or owner != schema or delete or update:
            issues.append(f"{table}: unexpected foreign key behavior")
        links[table].setdefault(num, []).append((target, child, parent))
    if actual.keys() != plan["tables"].keys():
        issues.append("Table inventory differs")
    for name, table in plan["tables"].items():
        for col, spec in table["columns"].items():
            if actual[name].get(col) != (spec["type"], spec["nullable"], spec["identity"]):
                issues.append(f"{name}.{col}: column definition differs")
        if list(actual[name]) != list(table["columns"]):
            issues.append(f"{name}: column inventory differs")
        if keys[name] != table["key"]:
            issues.append(f"{name}: primary key differs")
        expected = [
            [
                (link["target"], child, parent)
                for child, parent in zip(link["columns"], link["references"], strict=True)
            ]
            for link in table["foreign_keys"]
        ]
        if sorted(expected) != sorted(links[name].values()):
            issues.append(f"{name}: foreign keys differ")
    return issues


def projection(name: str, col: dict) -> str:
    """Avoid driver datetime truncation, UTC normalization and embedded NUL termination."""
    kind = col["type"].split("(")[0]
    ref = quote(name)
    if kind in ("nvarchar", "nchar"):
        return f"CONVERT(varbinary(max),{ref})"
    if kind == "datetimeoffset":
        return f"CONVERT(varchar(40),CAST({ref} AS datetime2(7)),126)+DATENAME(TZOFFSET,{ref})"
    if kind in TEMPORAL or kind in ("decimal", "uniqueidentifier"):
        return (
            f"CONVERT(varchar(80),{ref},126)" if kind in TEMPORAL else f"CONVERT(varchar(80),{ref})"
        )
    return ref


def read_value(value: Any, col: dict) -> str | None:
    """Decode the ODBC projection without converting exact values through floats."""
    if value is None:
        return None
    kind = col["type"].split("(")[0]
    if kind in ("nvarchar", "nchar"):
        return bytes(value).decode("utf-16-le")
    if kind in ("binary", "varbinary"):
        return bytes(value).hex()
    if kind == "bit":
        return str(int(value))
    return str(value)


def canonical(value: str | None, col: dict) -> str | None:
    """Compare by target semantics, preserving offsets as well as timestamp instants."""
    if value is None:
        return None
    kind = col["type"].split("(")[0]
    if kind == "decimal":
        return edm.Decimal.to_sql_key(Decimal(value))
    if kind in ("float", "real"):
        return str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    if kind == "uniqueidentifier":
        return value.lower()
    if kind == "datetimeoffset":
        zone = value[-6:] if not value.upper().endswith("Z") else "+00:00"
        return (
            edm.DateTime.to_sql_key(value[:-6] if not value.upper().endswith("Z") else value[:-1])
            + zone
        )
    if kind == "datetime2":
        return edm.DateTime.to_sql_key(value)
    if kind == "time":
        return edm.TimeOfDay.to_sql_key(value)
    return value


def difference(column: dict, expected: str | None, actual: str | None) -> str:
    """Classify non-equivalent cells without including either value."""
    if expected is None or actual is None:
        return "null_or_empty" if "" in (expected, actual) else "null"
    primitive = column["primitive"]
    if primitive == "Edm.DateTimeOffset" and column["type"].startswith("datetimeoffset"):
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


def key_of(table: dict, values: dict) -> str:
    """Build an exact composite comparison key confined to the temporary index."""
    return json.dumps([canonical(values[k], table["columns"][k]) for k in table["key"]])


def verify(cursor: Any, plan: dict, directory: Path) -> dict:
    """Stream the database through a temporary key index. Return value-free diagnostics."""
    profile = SQLServerProfile(plan["dialect"], plan["schema"])
    issues = structure(cursor, plan)
    result: dict = {
        "structure": issues,
        "tables": {},
        "passed": not issues,
        "unverified": [
            "Live source consistency",
            "Source comparison behavior",
            "Original indexes, expressions and permissions",
        ],
    }
    if issues:
        return result
    if evidence := plan["provenance"].get("behavior"):
        result["behavior"] = replay(cursor, evidence)
        result["unverified"][1] = "Behavior beyond tested literals and database defaults"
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
            output = ", ".join(projection(col, spec) for col, spec in columns.items())
            failures: Counter[str] = Counter()
            equivalent: Counter[str] = Counter()
            kinds: dict[str, Counter[str]] = defaultdict(Counter)
            count = unexpected = checked = 0
            for row in cursor.execute(f"SELECT {output} FROM {profile.table(name)}"):
                count += 1
                values = {k: read_value(v, columns[k]) for k, v in zip(columns, row, strict=True)}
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
