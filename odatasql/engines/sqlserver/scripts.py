"""Publish deterministic T-SQL scripts, typed comparison data and documentation."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from html import escape
from pathlib import Path

from odatasql.provenance.detection import markdown
from odatasql.provenance.render import source_markdown

from .profile import SQLServerProfile, align_keys, names
from .values import literal

FILES = ("schema.sql", "data.sql", "constraints.sql", "values.jsonl")


def write_json(path: Path, content: dict) -> None:
    """Use deterministic UTF-8 output on all hosts."""
    path.write_bytes((json.dumps(content, indent=2, ensure_ascii=False) + "\n").encode())


def digest(path: Path) -> str:
    """Hash even large data scripts with bounded memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_scripts(
    out: Path, db: sqlite3.Connection, profile: SQLServerProfile, plan: dict, assessment: dict
) -> None:
    """Create a script for an unused schema and separate transactional loader inputs."""
    tables = plan["tables"]
    align_keys(tables)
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
    plan["sha256"] = {file: digest(out / file) for file in FILES}
    plan["provenance"] = assessment
    write_json(out / "mapping.json", plan)
    decisions = {
        name: {
            key: {k: v for k, v in col.items() if k != "facets"}
            for key, col in table["columns"].items()
        }
        for name, table in tables.items()
    }
    write_json(
        out / "provenance.json",
        {
            **assessment,
            "columns": decisions,
            "limitations": plan["limitations"],
            "unresolved_relationships": plan["unresolved_relationships"],
        },
    )
    lines = [
        "# Native snapshot",
        "",
        markdown(assessment),
        "## Limitations",
        "",
        *plan["limitations"],
        "",
    ]
    for name, table in tables.items():
        lines.extend(
            [
                f"    {profile.table(name)} · {table['rows']} rows",
                f"    Primary key {names(table['key'])}",
            ]
        )
        for key, col in table["columns"].items():
            lines.append(f"    {key} · {col['edm']} → {col['type']} ({col['status']})")
            if col["identity"]:
                lines.append("        IDENTITY · explicit snapshot keys")
            if col["alternatives"]:
                lines.append("        Alternatives · " + ", ".join(col["alternatives"]))
            lines.extend("        " + reason for reason in col["limitations"])
        for link in table["foreign_keys"]:
            lines.append(
                f"    {names(link['columns'])} → {link['target']} ({names(link['references'])})"
            )
        lines.append("")
    for link in plan["unresolved_relationships"]:
        lines.append(f"    Unresolved · {link['relationship']} · {link['reason']}")
    (out / "provenance.md").write_bytes("\n".join(lines).encode())
    lines.extend(source_markdown(plan))
    text = "\n".join(lines)
    (out / "schema.md").write_bytes(text.encode())
    (out / "schema.html").write_bytes(
        (
            '<!doctype html><meta charset="utf-8"><title>Native snapshot</title><pre style="white-space:pre-wrap">'
            + escape(text)
            + "</pre>"
        ).encode()
    )
