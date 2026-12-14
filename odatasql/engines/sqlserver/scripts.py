"""Publish deterministic T-SQL scripts, typed comparison data and documentation."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

from ..native.artifacts import FILES, publish
from ..native.layout import align_keys
from .profile import SQLServerProfile, names
from .values import literal


def reference_type(members: list[dict], root: dict) -> str:
    """Keep SQL Server keys indexable when a referenced value requires text."""
    if any(col["status"] == "fallback" for col in members):
        if any(col["type"].startswith(("binary", "varbinary")) for col in members):
            raise ValueError("Cannot safely change the width of a binary key.")
        return "nvarchar(450)"
    return root["type"]


def write_scripts(
    out: Path, db: sqlite3.Connection, profile: SQLServerProfile, plan: dict, assessment: dict
) -> None:
    """Create a script for an unused schema and separate transactional loader inputs."""
    tables = plan["tables"]
    align_keys(tables, resolve=reference_type)
    schema, links = profile.ddl(tables)
    (out / "schema.sql").write_bytes(schema.encode())
    (out / "constraints.sql").write_bytes(links.encode())
    with (
        (out / "data.sql").open("w", encoding="utf8", newline="\n") as sql,
        (out / "values.jsonl").open("w", encoding="utf8", newline="\n") as expected,
    ):
        for name, table in tables.items():
            columns = table["columns"]
            target = profile.table(name)
            identity = any(col["identity"] for col in columns.values())
            if identity and table["rows"]:
                sql.write(f"SET IDENTITY_INSERT {target} ON;\n")
            if table["rows"]:
                prefix = f"INSERT INTO {target} ({names(list(columns))}) VALUES ("
                for (text,) in db.execute("SELECT v FROM spool WHERE t=? ORDER BY k", (name,)):
                    values = json.loads(text)
                    parts = [literal(spec, values[col]) for col, spec in columns.items()]
                    sql.write(prefix + ", ".join(parts) + ");\n")
                    expected.write(json.dumps([name, values]) + "\n")
            if identity and table["rows"]:
                sql.write(f"SET IDENTITY_INSERT {target} OFF;\n")
    with (out / "reconstruct.sql").open("wb") as script:
        script.write(b"SET XACT_ABORT ON;\nBEGIN TRY\nBEGIN TRANSACTION;\n")
        for filename in FILES[:3]:
            with (out / filename).open("rb") as part:
                shutil.copyfileobj(part, script)
        script.write(
            b"COMMIT;\nEND TRY\nBEGIN CATCH\nIF XACT_STATE() <> 0 ROLLBACK;\nTHROW;\nEND CATCH;\n"
        )
    publish(out, plan, assessment, profile.table, names)
