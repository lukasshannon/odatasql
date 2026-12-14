"""Build SQL Server or Azure SQL DDL from the compiler's resolved relational layout."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..native.layout import native_plan
from .values import choose, encode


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


@dataclass(frozen=True)
class SQLServerProfile:
    """Shared SQL Server 2022 and Azure SQL Database snapshot profile."""

    dialect: str
    schema: str
    encode = staticmethod(encode)

    def write(self, out: Path, db: sqlite3.Connection, plan: dict, assessment: dict) -> None:
        """Publish this T-SQL recipe and its verification inputs."""
        from .scripts import write_scripts

        write_scripts(out, db, self, plan, assessment)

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
        return native_plan(sql, report, self.dialect, self.schema, choose)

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
