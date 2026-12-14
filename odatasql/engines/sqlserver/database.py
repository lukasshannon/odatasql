"""Optional, transactional SQL Server loading and read-only verification."""

from __future__ import annotations

import importlib
import json
from contextlib import closing
from pathlib import Path
from typing import Any

from .profile import SQLServerProfile
from .scripts import FILES, digest, write_json
from .verify import verify


def execute(cursor: Any, sql: str) -> None:
    """Drain all statement results so late SQL errors cannot be missed."""
    cursor.execute(sql)
    while cursor.nextset():
        pass


def load_scripts(cursor: Any, directory: Path) -> None:
    """Execute generated fragments in bounded batches on the same connection."""
    execute(cursor, "SET XACT_ABORT ON; SET NOCOUNT ON;")
    execute(cursor, (directory / "schema.sql").read_text("utf8"))
    with (directory / "data.sql").open(encoding="utf8") as script:
        batch = []
        size = 0
        for line in script:
            batch.append(line)
            size += len(line)
            if len(batch) >= 100 or size >= 1048576:
                execute(cursor, "".join(batch))
                batch = []
                size = 0
        if batch:
            execute(cursor, "".join(batch))
    links = (directory / "constraints.sql").read_text("utf8")
    if links.strip():
        execute(cursor, links)


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Load a trusted recipe only into a fresh schema, verifying before commit."""
    try:
        driver = importlib.import_module("pyodbc")
    except ImportError:
        raise ValueError("Install odatasql[sqlserver] and a SQL Server ODBC driver.") from None
    plan = json.loads((directory / "mapping.json").read_bytes())
    profile = SQLServerProfile(plan["dialect"], plan["schema"])
    for filename in FILES:
        if digest(directory / filename) != plan["sha256"][filename]:
            raise ValueError(f"{filename} differs from the generated recipe.")
    phase = "connection"
    try:
        with closing(driver.connect(connection, timeout=15, autocommit=False)) as db:
            cursor = db.cursor()
            phase = "schema check"
            exists = cursor.execute("SELECT SCHEMA_ID(?)", profile.schema).fetchval() is not None
            if load and not exists:
                phase = "load"
                load_scripts(cursor, directory)
            phase = "verification"
            result = verify(cursor, plan, directory)
            if load and result["passed"] and not exists:
                phase = "commit"
                db.commit()
            else:
                db.rollback()
    except Exception:
        raise ValueError(
            f"SQL Server {phase} failed. Check target access, driver, schema and data constraints."
        ) from None
    result["operation"] = "load" if load and not exists else "verify"
    write_json(directory / "verification.json", result)
    lines = [
        "# Snapshot verification",
        "",
        "Passed" if result["passed"] else "Failed",
        "",
        *result["structure"],
    ]
    for name, item in result["tables"].items():
        lines.append(
            f"    {name}: {item['actual']} of {item['expected']} rows, {item['cells_checked']} cells checked, {item['missing']} missing, {item['unexpected']} unexpected."
        )
        for key in ("mismatches", "equivalent_spelling"):
            for column, count in item[key].items():
                lines.append(f"        {column} · {key} {count}")
    if "behavior" in result:
        lines.extend(["", "## Behavioral comparisons (advisory)", ""])
        for check in result["behavior"]:
            lines.append(
                f"    {check['id']} · {check['status']} · service {check['source']} · target {check['target']}"
            )
    lines.extend(["", "## Unverified", "", *result["unverified"], ""])
    (directory / "verification.md").write_bytes("\n".join(lines).encode())
    return result
