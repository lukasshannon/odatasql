"""Render the physical SQLite schema as a GitHub-readable Mermaid diagram."""

from __future__ import annotations

import sqlite3
import string
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing
from html import escape
from itertools import groupby
from typing import NamedTuple

from odatasql.provenance.detection import markdown as provenance_markdown
from odatasql.provenance.render import source_markdown
from odatasql.sqlite import MappingReport
from odatasql.sqlite.storage.choices import choice_storage_type
from odatasql.sqlite.storage.columns import q

# Mermaid entity codes keep model text inside quoted labels. Show literal line
# breaks as escapes so defaults cannot split a node or the Markdown code fence.
LABEL_ESCAPES = {ord(c): f"#{ord(c)};" for c in '"<>#&|`%\\'}
LABEL_ESCAPES.update({ord("\n"): r"\n", ord("\r"): r"\r", ord("\t"): r"\t"})


def label(value: str) -> str:
    """Escape identifier and default text for a quoted Mermaid label."""
    return value.translate(LABEL_ESCAPES)


class ForeignKey(NamedTuple):
    """One SQLite foreign key with its diagram number and ordered PRAGMA rows."""

    number: int
    fields: list[sqlite3.Row]
    target_columns: list[str]
    target_table: str

    def action_details(self) -> str:
        """Describe non-default update and delete actions for this constraint."""
        details = ""
        for action in ("update", "delete"):
            rule = self.fields[0]["on_" + action]
            if rule != "NO ACTION":
                details += f" · on {action} {rule.lower()}"
        return details

    def column_marks(self) -> Iterator[tuple[str, str]]:
        """Label each referencing column with its position in a composite key."""
        for field in self.fields:
            mark = f"FK{self.number}"
            if len(self.fields) > 1:
                mark += f".{field['seq'] + 1}"
            yield field["from"], mark


ASCII_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def schema_names(objects: Sequence[sqlite3.Row]) -> dict[str, str]:
    """Index the declared names using SQLite's ASCII-only identifier case folding."""
    return {row["name"].translate(ASCII_FOLD): row["name"] for row in objects}


def foreign_keys(
    db: sqlite3.Connection, name: str, names: Mapping[str, str]
) -> Iterator[ForeignKey]:
    """Group PRAGMA rows by constraint and retain the column order of composite foreign keys."""
    rows = db.execute(f"PRAGMA main.foreign_key_list({q(name)})")
    ordered = sorted(rows, key=lambda row: (row["id"], row["seq"]))
    parent_columns: dict[str, list[sqlite3.Row]] = {}
    for foreign_id, parts in groupby(ordered, key=lambda row: row["id"]):
        fields = list(parts)
        reference = fields[0]["table"]
        parent = names.get(reference.translate(ASCII_FOLD))
        if parent is None:
            raise ValueError(f"{name}: foreign key references missing table {reference}")
        if parent not in parent_columns:
            parent_columns[parent] = db.execute(f"PRAGMA main.table_xinfo({q(parent)})").fetchall()
        columns = parent_columns[parent]
        if fields[0]["to"] is None:
            target_columns = [
                col["name"] for col in sorted(columns, key=lambda col: col["pk"]) if col["pk"]
            ]
            if len(target_columns) != len(fields):
                raise ValueError(f"{name}: foreign key does not match the primary key of {parent}")
        else:
            declared_names = schema_names(columns)
            target_columns = []
            for field in fields:
                reference = field["to"]
                column = declared_names.get(reference.translate(ASCII_FOLD))
                if column is None:
                    raise ValueError(
                        f"{name}: foreign key references missing column {parent}.{reference}"
                    )
                target_columns.append(column)
        yield ForeignKey(foreign_id + 1, fields, target_columns, parent)


def table_edges(
    db: sqlite3.Connection, name: str, nodes: Mapping[str, str], names: Mapping[str, str]
) -> tuple[dict[str, list[str]], list[str]]:
    """Return per-column key labels and the corresponding Mermaid edges."""
    marks = defaultdict(list)
    edges = []
    for foreign_key in foreign_keys(db, name, names):
        for column, mark in foreign_key.column_marks():
            marks[column].append(mark)
        sources = ", ".join(label(field["from"]) for field in foreign_key.fields)
        targets = ", ".join(map(label, foreign_key.target_columns))
        target = nodes[foreign_key.target_table]
        text = f"FK{foreign_key.number} · {sources} → {targets}"
        text += foreign_key.action_details()
        edges.append(f'    {nodes[name]} -->|"{text}"| {target}')
    return marks, edges


def nullable_columns(
    db: sqlite3.Connection, name: str, kind: str, columns: Sequence[sqlite3.Row]
) -> set[str]:
    """Identify columns that can store NULL, including SQLite's rowid primary-key rules."""
    if kind != "table":
        return set()
    nullable = {col["name"] for col in columns if not col["notnull"]}
    primary = [col for col in columns if col["pk"]]
    if len(primary) == 1 and primary[0]["type"].upper() == "INTEGER":
        # INTEGER PRIMARY KEY DESC has a separate index and does not alias rowid.
        indexes = db.execute(f"PRAGMA main.index_list({q(name)})")
        if not any(index["origin"] == "pk" for index in indexes):
            nullable.discard(primary[0]["name"])
    return nullable


def column_labels(
    db: sqlite3.Connection,
    name: str,
    kind: str,
    foreign_keys: Mapping[str, list[str]],
    columns: Sequence[sqlite3.Row],
) -> Iterator[str]:
    """Describe ordinary and generated columns in SQLite declaration order."""
    nullable = nullable_columns(db, name, kind, columns)
    composite = sum(bool(col["pk"]) for col in columns) > 1
    for col in columns:
        marks = []
        if col["pk"]:
            marks.append(f"PK{col['pk']}" if composite else "PK")
        marks.extend(foreign_keys[col["name"]])
        text = f"<b>{' / '.join(marks)}</b> · " if marks else ""
        text += label(col["name"])
        if col["type"]:
            text += " · " + label(col["type"])
        if col["name"] in nullable:
            text += "?"
        if col["dflt_value"] is not None:
            text += " = " + label(col["dflt_value"])
        if col["hidden"] in (2, 3):
            text += " · generated"
        yield text


def source_mappings(report: MappingReport) -> Iterator[tuple[str, str, Sequence[str], str]]:
    """Pair source declarations with the physical objects named by the compiler."""
    owners = {}
    for name, entity in report.get("entities", {}).items():
        owners[entity["table"]] = name
        yield name, "Entity type", entity["write_tables"], (
            "Table" if len(entity["write_tables"]) == 1 else "Joined tables"
        )
    for collection in report.get("collections", []):
        owner = collection["owner_table"]
        source = f"{owners.get(owner, owner)}.{collection['property']}"
        owners[collection["collection_table"]] = source
        yield source, "Collection", [collection["collection_table"]], "Owned table"
    for name, enum in report.get("enumerations", {}).items():
        yield name, "Enum type", [enum["view"]], "Lookup view"
    for container in report.get("entity_containers", {}).values():
        for resource in container["resources"].values():
            binding = resource.get("singleton_binding")
            if binding:
                yield resource["declaration"], "Singleton", [binding["table"]], "Binding table"


def diagram_cell(value: str) -> str:
    """Escape a declaration for a Markdown table cell containing inline HTML."""
    return (
        "<code>"
        + escape(value).replace("|", "&#124;").replace("\n", "&#10;").replace("`", "&#96;")
        + "</code>"
    )


def schema_diagram(sql: str, report: MappingReport) -> str:
    """Describe every table, view and declared foreign key in the compiled DDL."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        return markdown_diagram(db, report)


def schema_objects(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return user tables and views in stable name order."""
    return db.execute(
        "SELECT name, type FROM main.sqlite_schema WHERE type IN ('table', 'view') "
        "AND name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()


def markdown_diagram(db: sqlite3.Connection, report: MappingReport) -> str:
    """Render the source mapping and key diagram from an already instantiated recipe."""
    lines = ["# OData to SQLite", ""]
    lines.extend(source_markdown(report))
    if "provenance" in report:
        lines.append(provenance_markdown(report["provenance"]))
    mappings = list(source_mappings(report))
    if mappings:
        lines.extend(["| OData declaration (input) | SQLite storage (output) |", "|---|---|"])
        for source, kind, targets, storage in mappings:
            names = " + ".join(map(diagram_cell, targets))
            lines.append(f"| {kind} {diagram_cell(source)} | {storage} {names} |")
        lines.append("")
    lines.extend(
        [
            "## SQLite tables and foreign keys",
            "",
            "PK marks a primary key. PK1 and PK2 give its column order. FK numbers identify arrows within each "
            "source table. FK1.1 and FK1.2 are the ordered columns of one foreign key. A question mark marks "
            "a nullable table column. An equals sign introduces its SQL default.",
            "",
        ]
    )
    objects = schema_objects(db)
    if not objects:
        return "\n".join([*lines, "This recipe declares no tables or views.", ""])
    names_by_identifier = schema_names(objects)
    nodes = {row["name"]: f"n{i}" for i, row in enumerate(objects)}
    lines.extend(["```mermaid", "flowchart BT"])
    edges = []
    column_types = {}
    for name, kind in objects:
        marks, foreign_edges = table_edges(db, name, nodes, names_by_identifier)
        edges.extend(foreign_edges)
        fields = [f"<b>{label(name)}</b>", "SQLite " + kind]
        columns = db.execute(f"PRAGMA main.table_xinfo({q(name)})").fetchall()
        column_types[name] = {col["name"]: col["type"] for col in columns}
        fields.extend(column_labels(db, name, kind, marks, columns))
        lines.append(f'    {nodes[name]}["{"<br/>".join(fields)}"]')
    for enum in report.get("enumerations", {}).values():
        for column in enum["columns"]:
            source = nodes[column["table"]]
            text = label(column["column"]) + " → value (enum lookup)"
            edges.append(f'    {source} -. "{text}" .-> {nodes[enum["view"]]}')
    choices = report.get("choices", {})
    for entity, fields in choices.get("storage", {}).items():
        for field, location in fields.items():
            source = nodes[location["table"]]
            target = nodes[choices["values_table"]]
            column = location["column"]
            kind = choices["fields"][entity][field]["kind"]
            if column_types[location["table"]][column] != choice_storage_type(kind):
                continue
            if kind == "MultiSelectPicklist":
                column += " (each selected code)"
            text = label(f"{column} → value ({entity}.{field} Choice lookup)")
            edges.append(f'    {source} -. "{text}" .-> {target}')
    return "\n".join([*lines, *edges, "```", ""])
