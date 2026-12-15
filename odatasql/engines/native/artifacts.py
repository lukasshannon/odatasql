"""Publish deterministic native scripts, typed comparison data and documentation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from html import escape
from pathlib import Path

from odatasql.provenance.detection import markdown
from odatasql.provenance.render import source_markdown

FILES = ("schema.sql", "data.sql", "constraints.sql", "values.jsonl")


def write_json(path: Path, content: dict) -> None:
    """Use deterministic UTF-8 output on all hosts."""
    path.write_bytes((json.dumps(content, indent=2, ensure_ascii=False) + "\n").encode())


def digest(path: Path) -> str:
    """Hash even large data scripts with bounded memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_plan(directory: Path) -> dict:
    """Read a native mapping without echoing malformed input in diagnostics."""
    try:
        plan = json.loads((directory / "mapping.json").read_bytes())
        if (
            not isinstance(plan, dict)
            or not isinstance(plan.get("dialect"), str)
            or not isinstance(plan.get("schema"), str)
            or not isinstance(plan.get("tables"), dict)
            or not isinstance(plan.get("sha256"), dict)
        ):
            raise ValueError
        return plan
    except (OSError, ValueError, RecursionError):
        raise ValueError("Expected a readable native mapping.json.") from None


def check_files(directory: Path, plan: dict) -> None:
    """Check fixed paths before opening a connection. Older recipes hashed only fragments."""
    checks = plan["sha256"]
    files = FILES + ("reconstruct.sql",) if "reconstruct.sql" in checks else FILES
    for name in files:
        path = directory / name
        if path.is_symlink() or not path.is_file() or digest(path) != checks.get(name):
            raise ValueError(f"{name} differs from the generated recipe.")


def publish(
    out: Path,
    plan: dict,
    assessment: dict,
    table_name: Callable[[str], str],
    names: Callable[[list[str]], str],
) -> None:
    """Publish checksums, source evidence and comparable reports across dialects."""
    tables = plan["tables"]
    plan["sha256"] = {file: digest(out / file) for file in (*FILES, "reconstruct.sql")}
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
                f"    {table_name(name)} · {table['rows']} rows",
                f"    Primary key {names(table['key'])}",
            ]
        )
        for key, col in table["columns"].items():
            lines.append(f"    {key} · {col['edm']} → {col['type']} ({col['status']})")
            lines.append("        Evidence · " + ", ".join(col["evidence"]))
            source = col["source_store"]
            if source["status"] != "unknown":
                lines.append(
                    f"        Source type ({source['status']}) · " + ", ".join(source["types"])
                )
            if "offset_column" in col:
                lines.append(f"        {col['offset_column']} · text · original UTC offset")
            if col["identity"]:
                lines.append("        IDENTITY · explicit snapshot keys")
            if col["alternatives"]:
                lines.append("        Alternatives · " + ", ".join(col["alternatives"]))
            else:
                lines.append("        No alternative selected for this domain.")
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


def write_verification(directory: Path, result: dict) -> dict:
    """Write a machine-readable and a human-readable verification report."""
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
