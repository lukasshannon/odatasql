"""Load and verify trusted MySQL and MariaDB recipes with session-local settings."""

from __future__ import annotations

import importlib
import json
import re
import ssl
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from odatasql import edm
from odatasql.provenance.behavior import replay

from ..native.artifacts import FILES, digest, write_verification
from ..native.comparison import compare
from .profile import COLLATIONS, MySQLProfile, names, orphan_query, physical
from .values import offset


def driver() -> Any:
    """Require the optional client only for live operations."""
    try:
        return importlib.import_module("pymysql")
    except ImportError:
        raise ValueError("Install odatasql[mysql] for MySQL or MariaDB loading.") from None


def settings(uri: str, dialect: str) -> dict:
    """Accept a server URI without arbitrary driver options or local file access."""
    try:
        parsed = urlsplit(uri)
        if (
            parsed.scheme != dialect
            or not parsed.hostname
            or not parsed.username
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ValueError
        return dict(
            host=parsed.hostname,
            port=parsed.port or 3306,
            user=unquote(parsed.username),
            password=unquote(parsed.password or ""),
            charset="utf8mb4",
            connect_timeout=15,
            ssl=(
                None
                if parsed.hostname in ("127.0.0.1", "::1", "localhost")
                else ssl.create_default_context()
            ),
        )
    except ValueError:
        raise ValueError(
            f"Use a {dialect}://user:password@host:port URI without a database or query."
        ) from None


def normalize(kind: str) -> str:
    """Ignore integer display widths while retaining range and time precision."""
    kind = re.sub(r"^(tinyint|smallint|int|bigint)\(\d+\)", r"\1", kind.lower())
    return re.sub(r"^(time|datetime)\(0\)$", r"\1", kind)


def structure(cur: Any, plan: dict) -> list[str]:
    """Compare columns, storage engines, collation, indexes and ordered foreign keys."""
    schema = plan["schema"]
    cur.execute(
        "SELECT TABLE_NAME,ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s", (schema,)
    )
    if dict(cur.fetchall()) != {physical(t): "InnoDB" for t in plan["tables"]}:
        return ["Table inventory or storage engine differs."]
    issues = []
    for name, table in plan["tables"].items():
        args = (schema, physical(name))
        cur.execute(
            """SELECT COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,EXTRA,COLLATION_NAME
          FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s""",
            args,
        )
        observed = {
            k: (normalize(t), n == "YES", "auto_increment" in extra, collation)
            for k, t, n, extra, collation in cur
        }
        expected = {}
        for key, col in table["columns"].items():
            kind = normalize(col["type"])
            collation = plan["collation"] if kind.startswith(("varchar", "longtext")) else None
            expected[key] = (kind, col["nullable"], col["identity"], collation)
            if "offset_column" in col:
                expected[col["offset_column"]] = (
                    "varchar(6)",
                    col["nullable"],
                    False,
                    plan["collation"],
                )
        if observed != expected:
            issues.append(f"{name}: column type, collation, nullability or identity differs.")
        cur.execute(
            """SELECT INDEX_NAME,COLUMN_NAME,SUB_PART FROM information_schema.STATISTICS
          WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND NON_UNIQUE=0 ORDER BY INDEX_NAME,SEQ_IN_INDEX""",
            args,
        )
        indexes: dict[str, list] = defaultdict(list)
        for idx, key, prefix in cur:
            indexes[idx].append(key if not prefix else None)
        if indexes.pop("PRIMARY", []) != table["key"] or sorted(
            indexes.values(), key=str
        ) != sorted(table["unique"], key=str):
            issues.append(f"{name}: primary or unique keys differ.")
        cur.execute(
            """SELECT k.CONSTRAINT_NAME,k.COLUMN_NAME,k.REFERENCED_TABLE_SCHEMA,
            k.REFERENCED_TABLE_NAME,k.REFERENCED_COLUMN_NAME,r.DELETE_RULE,r.UPDATE_RULE
          FROM information_schema.KEY_COLUMN_USAGE k JOIN information_schema.REFERENTIAL_CONSTRAINTS r
            ON k.CONSTRAINT_SCHEMA=r.CONSTRAINT_SCHEMA AND k.CONSTRAINT_NAME=r.CONSTRAINT_NAME AND k.TABLE_NAME=r.TABLE_NAME
          WHERE k.TABLE_SCHEMA=%s AND k.TABLE_NAME=%s ORDER BY k.CONSTRAINT_NAME,k.ORDINAL_POSITION""",
            args,
        )
        relations: dict[str, list] = defaultdict(list)
        for constraint, key, ns, parent, target, delete, update in cur:
            relations[constraint].append(
                (
                    key,
                    ns,
                    parent,
                    target,
                    delete.replace("NO ACTION", "RESTRICT"),
                    update.replace("NO ACTION", "RESTRICT"),
                )
            )
        links = [
            [
                (
                    key,
                    schema,
                    physical(fk["target"]),
                    target,
                    fk.get("on_delete", "RESTRICT"),
                    "RESTRICT",
                )
                for key, target in zip(fk["columns"], fk["references"], strict=True)
            ]
            for fk in table["foreign_keys"]
        ]
        if sorted(relations.values()) != sorted(links):
            issues.append(f"{name}: foreign keys or actions differ.")
    return issues


def canonical(value: str | None, col: dict) -> str | None:
    """Compare exact numerics and original timestamp offsets independently."""
    if value is None:
        return None
    kind = col["type"]
    if kind.startswith("decimal"):
        return edm.Decimal.to_sql_key(Decimal(value))
    if kind == "double":
        return str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    if "offset_column" in col:
        zone = offset(value)
        return edm.DateTime.to_sql_key(value[: -len(zone)]) + zone
    if kind.startswith("datetime"):
        return edm.DateTime.to_sql_key(value)
    if kind.startswith("time"):
        return edm.TimeOfDay.to_sql_key(value)
    return value


def decode(value: Any, zone: str | None) -> str | None:
    """Restore the local clock and exact bytes without routing decimals through floats."""
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, datetime):
        if zone:
            minutes = (
                0
                if zone.upper() == "Z"
                else (int(zone[1:3]) * 60 + int(zone[4:])) * (-1 if zone.startswith("-") else 1)
            )
            return (value + timedelta(minutes=minutes)).isoformat() + zone
        return value.isoformat()
    if isinstance(value, timedelta):
        if not timedelta(0) <= value < timedelta(days=1):
            raise ValueError("Invalid time of day.")
        return (datetime(2000, 1, 1) + value).time().isoformat()
    return str(value)


def verify(db: Any, profile: MySQLProfile, plan: dict, directory: Path) -> dict:
    """Validate all existing rows even when the data transaction contained cycles."""
    with db.cursor() as cur:
        issues = structure(cur, plan)
        result: dict = {
            "structure": issues,
            "passed": not issues,
            "tables": {},
            "unverified": [
                "Original defaults and check expressions",
                "Source isolation",
                "Behavior beyond tested literals",
            ],
        }
        if issues:
            return result
        for name, table in plan["tables"].items():
            for fk in table["foreign_keys"]:
                cur.execute(orphan_query(profile.table(name), profile.table(fk["target"]), fk))
                if cur.fetchone():
                    issues.append(f"{name}: unmatched foreign key.")
                    result["passed"] = False
        if evidence := plan["provenance"].get("behavior"):
            result["behavior"] = replay(cur, evidence, mysql=True)

    def read_rows(name: str, columns: dict) -> Iterator[dict]:
        fields = [*columns, *(c["offset_column"] for c in columns.values() if "offset_column" in c)]
        with db.cursor(driver().cursors.SSCursor) as cur:
            cur.execute(f"SELECT {names(fields)} FROM {profile.table(name)}")
            for row in cur:
                record = dict(zip(fields, row, strict=True))
                yield {
                    k: decode(record[k], record.get(c.get("offset_column")))
                    for k, c in columns.items()
                }

    return compare(plan, directory, result, read_rows, canonical)


def execute_file(cur: Any, path: Path) -> None:
    """Run one generated statement per line without enabling multi-statement requests."""
    with path.open(encoding="utf8") as stream:
        for line in stream:
            if line.strip():
                cur.execute(line)


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Create only an unused database. DDL commits separately from the InnoDB rows."""
    plan = json.loads((directory / "mapping.json").read_bytes())
    profile = MySQLProfile(plan["dialect"], plan["schema"])
    for file in FILES:
        if digest(directory / file) != plan["sha256"][file]:
            raise ValueError(f"{file} differs from the generated recipe.")
    client = driver()
    config = settings(connection, profile.dialect)
    phase = "connection"
    try:
        with client.connect(**config) as db:
            with db.cursor() as cur:
                phase = "engine and schema check"
                cur.execute("SELECT VERSION(),@@lower_case_table_names")
                version, fold = cur.fetchone()
                if ("mariadb" in version.lower()) != (profile.dialect == "mariadb") or fold:
                    raise ValueError
                cur.execute("SET NAMES utf8mb4 COLLATE " + COLLATIONS[profile.dialect])
                cur.execute(
                    "SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s",
                    (profile.schema,),
                )
                creating = load and not cur.fetchone()
                if creating:
                    phase = "schema creation"
                    execute_file(cur, directory / "schema.sql")
                    execute_file(cur, directory / "constraints.sql")
                # MySQL can start a transaction for the information_schema read.
                db.commit()
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute("START TRANSACTION" if creating else "START TRANSACTION READ ONLY")
                if creating:
                    phase = "data load"
                    cur.execute("SET SESSION foreign_key_checks=0")
                    execute_file(cur, directory / "data.sql")
                    cur.execute("SET SESSION foreign_key_checks=1")
            phase = "verification"
            result = verify(db, profile, plan, directory)
            if creating and result["passed"]:
                phase = "commit"
                db.commit()
            else:
                db.rollback()
    except Exception:
        raise ValueError(
            f"{profile.dialect} {phase} failed. Check server family, case-sensitive table names, connection and privileges. Schema objects may remain."
        ) from None
    result["operation"] = "load" if creating else "verify"
    return write_verification(directory, result)
