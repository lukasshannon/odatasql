"""Transactional PostgreSQL loading and read-only catalog and value checks."""

from __future__ import annotations

import importlib
import json
from collections.abc import Iterator
from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from odatasql import edm
from odatasql.provenance.behavior import replay

from ..native.artifacts import FILES, digest, write_verification
from ..native.comparison import compare
from .profile import PostgreSQLProfile, names


def structure(db: Any, plan: dict) -> list[str]:
    """Check object inventory, typmods, generated keys and ordered constraint endpoints."""
    schema = plan["schema"]
    tables = plan["tables"]
    actual = {
        name
        for name, in db.execute(
            """
        SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND c.relkind='r'""",
            (schema,),
        )
    }
    if actual != set(tables):
        return ["Table inventory differs."]
    issues = []
    for name, table in tables.items():
        expected = {}
        for key, col in table["columns"].items():
            expected[key] = (col["type"], not col["nullable"], "d" if col["identity"] else "")
            if "offset_column" in col:
                expected[col["offset_column"]] = ("text", not col["nullable"], "")
        columns = {
            k: (t, required, identity)
            for k, t, required, identity in db.execute(
                """
            SELECT a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,a.attidentity
            FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=%s AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped""",
                (schema, name),
            )
        }
        if columns != expected:
            issues.append(f"{name}: column type, nullability or identity differs.")
        keys = set()
        if table["key"]:
            keys.add(("p", tuple(table["key"]), None, None, ()))
        for unique in table["unique"]:
            keys.add(("u", tuple(unique), None, None, ()))
        for fk in table["foreign_keys"]:
            action = {"NO ACTION": "a", "CASCADE": "c", "SET NULL": "n", "RESTRICT": "r"}[
                fk.get("on_delete", "NO ACTION")
            ]
            keys.add(
                ("f" + action, tuple(fk["columns"]), schema, fk["target"], tuple(fk["references"]))
            )
        observed = set()
        for kind, local, ns, target, refs, valid in db.execute(
            """
            SELECT CASE WHEN x.contype='f' THEN 'f'||x.confdeltype::text ELSE x.contype::text END,
             ARRAY(SELECT attname FROM unnest(x.conkey) WITH ORDINALITY k(i,pos)
                   JOIN pg_attribute a ON a.attrelid=x.conrelid AND a.attnum=k.i ORDER BY pos),
             tn.nspname,t.relname,
             ARRAY(SELECT attname FROM unnest(x.confkey) WITH ORDINALITY k(i,pos)
                   JOIN pg_attribute a ON a.attrelid=x.confrelid AND a.attnum=k.i ORDER BY pos),
             x.convalidated AND (x.contype<>'f' OR x.confupdtype='a')
            FROM pg_constraint x JOIN pg_class c ON c.oid=x.conrelid
            JOIN pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_class t ON t.oid=x.confrelid LEFT JOIN pg_namespace tn ON tn.oid=t.relnamespace
            WHERE n.nspname=%s AND c.relname=%s AND x.contype IN ('p','u','f')""",
            (schema, name),
        ):
            if not valid:
                issues.append(f"{name}: constraint validation or action differs.")
            observed.add((kind, tuple(local), ns, target, tuple(refs)))
        if keys != observed:
            issues.append(f"{name}: primary, unique or foreign keys differ.")
    return issues


def canonical(value: str | None, col: dict) -> str | None:
    """Compare typed values while retaining original offsets and excessive precision."""
    if value is None:
        return None
    kind = col["type"]
    if kind.startswith("numeric"):
        return edm.Decimal.to_sql_key(Decimal(value))
    if kind in ("real", "double precision"):
        return str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    if kind == "uuid":
        return value.lower()
    if kind.endswith(" with time zone"):
        zone = value[-1:] if value.upper().endswith("Z") else value[-6:]
        return edm.DateTime.to_sql_key(value[: -len(zone)]) + zone
    if kind.startswith("timestamp"):
        return edm.DateTime.to_sql_key(value)
    if kind.startswith("time("):
        return edm.TimeOfDay.to_sql_key(value)
    return value


def read_value(value: Any, col: dict, zone: str | None) -> str | None:
    """Decode bytea and restore the original local clock before comparing offsets."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return (
            value.hex()
            if col["primitive"] in ("Edm.Binary", "Edm.Stream")
            else value.decode("utf8")
        )
    if zone:
        minutes = (
            0
            if zone.upper() == "Z"
            else (int(zone[1:3]) * 60 + int(zone[4:])) * (-1 if zone.startswith("-") else 1)
        )
        return (
            value.astimezone(timezone(timedelta(minutes=minutes))).replace(tzinfo=None).isoformat()
            + zone
        )
    if col["type"] == "boolean":
        return str(int(value))
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def verify(db: Any, profile: PostgreSQLProfile, plan: dict, directory: Path) -> dict:
    """Compare a consistent snapshot, streaming rows with a server-side cursor."""
    issues = structure(db, plan)
    result: dict = {
        "passed": not issues,
        "structure": issues,
        "tables": {},
        "unverified": [
            "Live source consistency",
            "Original defaults, permissions, indexes and check expressions",
            "Behavior beyond tested literals",
        ],
    }
    if issues:
        return result
    if evidence := plan["provenance"].get("behavior"):
        with db.cursor() as cursor:
            result["behavior"] = replay(cursor, evidence, postgresql=True)

    def read_rows(name: str, columns: dict) -> Iterator[dict]:
        fields = [
            *columns,
            *(col["offset_column"] for col in columns.values() if "offset_column" in col),
        ]
        with db.cursor(name="snapshot_rows") as cur:
            cur.execute(f"SELECT {names(fields)} FROM {profile.table(name)}")
            for row in cur:
                record = dict(zip(fields, row, strict=True))
                yield {
                    k: read_value(record[k], c, record.get(c.get("offset_column")))
                    for k, c in columns.items()
                }

    return compare(plan, directory, result, read_rows, canonical)


def driver() -> Any:
    """Import the optional driver only for live operations."""
    try:
        return importlib.import_module("psycopg")
    except ImportError:
        raise ValueError("Install odatasql[postgresql] for live PostgreSQL operations.") from None


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Load trusted artifacts once and commit only after successful verification."""
    pg = driver()
    plan = json.loads((directory / "mapping.json").read_bytes())
    profile = PostgreSQLProfile(plan["schema"])
    if plan["dialect"] != "postgresql":
        raise ValueError("Expected a PostgreSQL recipe.")
    for file in FILES:
        if digest(directory / file) != plan["sha256"][file]:
            raise ValueError(f"{file} differs from the generated recipe.")
    phase = "connection"
    try:
        with pg.connect(connection, connect_timeout=15) as db:
            db.execute(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ" + ("" if load else " READ ONLY")
            )
            db.execute("SET LOCAL search_path=pg_catalog")
            db.execute("SET LOCAL TIME ZONE 'UTC'")
            db.execute("SET LOCAL DateStyle='ISO, YMD'")
            if db.execute("SHOW server_encoding").fetchone()[0] != "UTF8":
                raise ValueError
            exists = db.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname=%s", (profile.schema,)
            ).fetchone()
            creating = load and not exists
            if creating:
                phase = "schema creation"
                db.execute((directory / "schema.sql").read_text(encoding="utf8"))
                phase = "data load"
                with (directory / "data.sql").open(encoding="utf8") as data:
                    with db.pipeline() as pipeline:
                        for i, line in enumerate(data, 1):
                            db.execute(line, prepare=False)
                            if i % 500 == 0:
                                pipeline.sync()
                phase = "constraint validation"
                links = (directory / "constraints.sql").read_text(encoding="utf8")
                if links.strip():
                    db.execute(links)
            phase = "verification"
            result = verify(db, profile, plan, directory)
            if not creating or not result["passed"]:
                db.rollback()
            phase = "commit"
    except Exception:
        raise ValueError(
            f"PostgreSQL {phase} failed. Check connection, UTF-8 database, permissions and constraints."
        ) from None
    result["operation"] = "load" if creating else "verify"
    return write_verification(directory, result)
