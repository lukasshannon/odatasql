"""Build SQL Server or Azure SQL DDL from the compiler's resolved relational layout."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass

from odatasql.sqlite.storage.columns import q

from .values import choose


def quote(name: str) -> str:
    """Quote a SQL Server identifier, excluding script directives and silent truncation."""
    if (
        not name
        or len(name.encode("utf-16-le")) > 256
        or not name.isprintable()
        or "$(" in name
        or name.endswith(" ")
    ):
        raise ValueError("Unsafe or oversized SQL Server identifier.")
    return "[" + name.replace("]", "]]") + "]"


def names(columns: list[str]) -> str:
    """Quote an ordered, possibly composite column list."""
    return ", ".join(map(quote, columns))


def tables_from_layout(db: sqlite3.Connection, report: dict) -> dict:
    """Use the verified layout for allocated names and joins, never translate SQLite SQL."""
    fields = {
        entity["table"]: {
            field["column"]: (path, field) for path, field in entity["properties"].items()
        }
        for entity in report["entities"].values()
    }
    for collection in report["collections"]:
        fields[collection["collection_table"]] = {
            field["column"]: (path, field) for path, field in collection["item_properties"].items()
        }
    recursive = {item["collection_table"] for item in report["collections"] if "recursion" in item}
    tables = {}
    for (name,) in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite!_%' ESCAPE '!' ORDER BY name"
    ):
        info = list(db.execute(f"PRAGMA table_xinfo({q(name)})"))
        keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
        columns = {}
        for _, col, kind, required, _, _, hidden in info:
            if hidden and not (name in recursive and col == "@ancestor"):
                raise ValueError(
                    f"{name}: generated comparison columns require an explicit native mapping."
                )
            if col in fields.get(name, {}):
                path, field = fields[name][col]
            else:
                primitive = {
                    "INTEGER": "Edm.Int64",
                    "BLOB": "Edm.Binary",
                    "TEXT": "Edm.String",
                    "ANY": "Edm.Double",
                }[kind]
                path = None
                field = {"type": primitive, "storage": {"primitive": primitive}, "facets": {}}
            spec = choose(field, key=col in keys)
            spec.update(nullable=not required, path=path)
            if spec["identity"] and not required:
                spec["identity"] = False
                spec["limitations"].append("Nullable identity stored as a writable snapshot.")
            if path is None:
                spec.update(status="generated", evidence=["relational layout"])
            columns[col] = spec
        links: dict[int, dict] = {}
        for number, _, target, child, parent, *_ in db.execute(
            f"PRAGMA foreign_key_list({q(name)})"
        ):
            link = links.setdefault(number, {"target": target, "columns": [], "references": []})
            link["columns"].append(child)
            link["references"].append(parent)
        tables[name] = {
            "columns": columns,
            "key": keys,
            "foreign_keys": list(links.values()),
            "unique": [],
            "recursive": name in recursive,
            "rows": 0,
        }
    return tables


def align_keys(tables: dict) -> None:
    """Propagate native domains to join columns, including both ends of cyclic references."""
    neighbors: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for name, table in tables.items():
        for fk in table["foreign_keys"]:
            target = tables[fk["target"]]
            if fk["references"] != target["key"] and fk["references"] not in target["unique"]:
                target["unique"].append(fk["references"])
            for child, parent in zip(fk["columns"], fk["references"], strict=True):
                a, b = (name, child), (fk["target"], parent)
                neighbors[a].add(b)
                neighbors[b].add(a)
    seen = set()
    for start in neighbors:
        if start in seen:
            continue
        cluster = {start}
        pending = [start]
        while pending:
            for other in neighbors[pending.pop()] - cluster:
                cluster.add(other)
                pending.append(other)
        seen.update(cluster)
        members = [tables[t]["columns"][c] for t, c in sorted(cluster)]
        root = max(members, key=lambda col: (col["key"], bool(col["path"])))
        if any(col["status"] == "fallback" for col in members):
            if any(col["type"].startswith(("binary", "varbinary")) for col in members):
                raise ValueError("Cannot safely change the width of a binary key.")
            root = {**root, "type": "nvarchar(450)"}
        for col in members:
            if col["type"] != root["type"]:
                col["limitations"].append("Storage aligned with referenced key.")
                col["type"] = root["type"]
            if col["path"] is None:
                col["primitive"] = root["primitive"]


@dataclass(frozen=True)
class SQLServerProfile:
    """Shared SQL Server 2022 and Azure SQL Database snapshot profile."""

    dialect: str
    schema: str

    def __post_init__(self) -> None:
        if self.dialect not in ("sqlserver", "azure-sql"):
            raise ValueError("Expected sqlserver or azure-sql.")
        if not re.fullmatch("[A-Za-z_][A-Za-z_0-9]{0,127}", self.schema):
            raise ValueError("Supply a simple, dedicated schema name.")

    def table(self, name: str) -> str:
        """Address only the chosen schema in the current database."""
        return quote(self.schema) + "." + quote(name)

    def plan(self, sql: str, report: dict) -> dict:
        """Create a fresh native mapping without exposing SQLite-specific enforcement claims."""
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(sql)
            tables = tables_from_layout(db, report)
        for entity, spec in report["entities"].items():
            table = tables[spec["table"]]
            table["entity_type"] = entity
            for col in table["columns"].values():
                if col["path"] is not None:
                    path = f"{entity}/{col['path']}"
                    col["declarations"] = report["source"]["targets"].get(path, [])
                    if col["declarations"]:
                        col["evidence"].append(path)
        return {
            "dialect": self.dialect,
            "schema": self.schema,
            "tables": tables,
            "resources": report["entity_containers"],
            "relationships": report["relationships"],
            "collections": [
                {k: item[k] for k in ("owner_table", "property", "collection_table", "position")}
                for item in report["collections"]
            ],
            "source": report["source"],
            "enumerations": {
                name: enum["members"] for name, enum in report.get("enumerations", {}).items()
            },
            "input_sha256": report["input_sha256"],
            "limitations": [
                "Generated physical names. Original schemas, collations, indexes, triggers, defaults and permissions are unknown.",
                "Foreign keys use NO ACTION. SQLite triggers, views and application obligations are not translated.",
                "Target database collation governs comparisons. Source snapshot isolation is unverified.",
            ],
        }

    def ddl(self, tables: dict) -> tuple[str, str]:
        """Build tables before loading and validate every FK after all rows, including cycles."""
        create = [
            f"IF SCHEMA_ID(N'{self.schema}') IS NOT NULL THROW 51000, 'Choose an unused schema.', 1;",
            f"EXEC(N'CREATE SCHEMA {quote(self.schema)}');",
        ]
        links = []
        for name, table in tables.items():
            fields = []
            if sum(bool(c["identity"]) for c in table["columns"].values()) > 1:
                raise ValueError(f"{name}: SQL Server permits only one identity per table.")
            for column, spec in table["columns"].items():
                identity = " IDENTITY(1,1)" if spec["identity"] else ""
                null = "NULL" if spec["nullable"] else "NOT NULL"
                definition = f"{quote(column)} {spec['type']}{identity} {null}"
                if spec["primitive"] == "Edm.SByte":
                    definition += f" CHECK ({quote(column)} BETWEEN -128 AND 127)"
                fields.append(definition)
            if table["recursive"]:
                fields.append(
                    "CHECK ([@parent] >= 0 AND [@parent] < [@node] AND (([@parent]=0 AND [@ancestor] IS NULL) OR ([@parent]>0 AND [@ancestor] IS NOT NULL AND [@ancestor]=[@parent])))"
                )
            if table["key"]:
                fields.append(f"PRIMARY KEY ({names(table['key'])})")
            for key in table["unique"]:
                fields.append(f"UNIQUE ({names(key)})")
            create.append(
                f"CREATE TABLE {self.table(name)} (\n    " + ",\n    ".join(fields) + "\n);"
            )
            for fk in table["foreign_keys"]:
                links.append(
                    f"ALTER TABLE {self.table(name)} WITH CHECK ADD FOREIGN KEY ({names(fk['columns'])}) REFERENCES {self.table(fk['target'])} ({names(fk['references'])});"
                )
        return "\n".join(create) + "\n", "\n".join(links) + "\n"
