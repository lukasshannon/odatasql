"""Generate reproducible InnoDB DDL and data for MySQL 8.4 and MariaDB 11.4."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ..native.artifacts import publish
from ..native.layout import align_keys, native_plan
from .values import choose, encode, literal, offset, string

COLLATIONS = {"mysql": "utf8mb4_0900_bin", "mariadb": "utf8mb4_nopad_bin"}


def quote(name: str) -> str:
    """Reject truncated, non-BMP or script-breaking identifiers."""
    if (
        not name
        or len(name) > 64
        or not name.isprintable()
        or name.endswith(" ")
        or any(ord(c) > 65535 for c in name)
    ):
        raise ValueError("Unsafe or oversized InnoDB identifier.")
    return "\x60" + name.replace("\x60", "\x60\x60") + "\x60"


def physical(name: str) -> str:
    """Allocate a stable portable identifier for qualified and synthetic table paths."""
    if len(name) > 64 or any(c in name for c in (".", "/", "\\")):
        return "odata_" + hashlib.sha256(name.encode()).hexdigest()[:32]
    return name


def names(columns: list[str]) -> str:
    """Quote a composite column list."""
    return ", ".join(map(quote, columns))


def key_domain(members: list[dict], root: dict) -> str:
    """Cover all observed reference widths without prefix indexes."""
    kinds = {c["type"] for c in members if c["path"] is not None}
    if "longtext" in kinds or "longblob" in kinds:
        return "longblob" if "longblob" in kinds else "longtext"
    if len(kinds) > 1:
        for prefix in ("varchar", "varbinary", "datetime", "time"):
            if all(t.startswith(prefix + "(") for t in kinds):
                return max(kinds, key=lambda t: int(t.split("(")[1][:-1]))
        if all(t.startswith("decimal") for t in kinds):
            return "longtext"
    return root["type"]


def plan_indexes(tables: dict) -> None:
    """Bound otherwise unindexable LOBs and refuse oversized composite indexes."""
    align_keys(tables, resolve=key_domain)
    for table in tables.values():
        for col in table["columns"].values():
            col["indexed"] = False
        for key in [
            table["key"],
            *table["unique"],
            *(fk["columns"] for fk in table["foreign_keys"]),
        ]:
            for name in key:
                col = table["columns"][name]
                col["indexed"] = True
                if col["type"] in ("longtext", "longblob"):
                    col["type"] = "varchar(191)" if col["type"] == "longtext" else "varbinary(764)"
                    col["limitations"].append(
                        "Bounded InnoDB index. Oversized values fail before publication."
                    )
            size = 0
            for name in key:
                kind = table["columns"][name]["type"]
                if kind.startswith("var"):
                    size += int(kind.split("(")[1][:-1]) * (4 if kind.startswith("varchar") else 1)
                else:
                    size += 32 if kind.startswith("decimal") else 8
            if size > 3072:
                raise ValueError(
                    "InnoDB index would exceed 3072 bytes. Prefix keys are not lossless."
                )


def orphan_query(target: str, parent: str, fk: dict) -> str:
    """Detect unmatched complete references, including cyclic and composite keys."""
    present = " AND ".join(f"c.{quote(k)} IS NOT NULL" for k in fk["columns"])
    match = " AND ".join(
        f"p.{quote(p)}=c.{quote(c)}" for c, p in zip(fk["columns"], fk["references"], strict=True)
    )
    return f"SELECT 1 FROM {target} c WHERE {present} AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE {match}) LIMIT 1"


@dataclass(frozen=True)
class MySQLProfile:
    """Target a dedicated database with strict SQL mode and no-pad UTF-8 text."""

    dialect: str
    schema: str
    encode = staticmethod(encode)

    def __post_init__(self) -> None:
        if (
            self.dialect not in COLLATIONS
            or not re.fullmatch("[A-Za-z_][A-Za-z_0-9]{0,63}", self.schema)
            or self.schema.lower() in {"mysql", "information_schema", "sys", "performance_schema"}
        ):
            raise ValueError("Choose a dedicated MySQL or MariaDB database name.")

    def table(self, name: str) -> str:
        """Address a table without depending on the client's selected database."""
        return quote(self.schema) + "." + quote(physical(name))

    def plan(self, sql: str, report: dict) -> dict:
        """Apply the selected engine's numeric and collation capabilities."""
        result = native_plan(
            sql, report, self.dialect, self.schema, partial(choose, dialect=self.dialect)
        )
        actual = set()
        for name, table in result["tables"].items():
            table["physical_name"] = physical(name)
            if physical(name) in actual:
                raise ValueError("Duplicate physical table identifier.")
            actual.add(physical(name))
        result["collation"] = COLLATIONS[self.dialect]
        result["limitations"].extend(
            [
                "Schema creation commits independently. A failed data transaction can leave empty tables.",
                "Binary no-pad UTF-8 comparison preserves case and trailing spaces. The source collation is unverified.",
            ]
        )
        return result

    def ddl(self, tables: dict) -> tuple[str, str, list[str]]:
        """Emit all tables, then direct keys, before opening the data transaction."""
        plan_indexes(tables)
        collation = COLLATIONS[self.dialect]
        create = [
            f"CREATE DATABASE {quote(self.schema)} CHARACTER SET utf8mb4 COLLATE {collation};",
            f"SET NAMES utf8mb4 COLLATE {collation};",
            "SET SESSION sql_mode='STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO,NO_BACKSLASH_ESCAPES';",
            "SET SESSION foreign_key_checks=1;",
        ]
        links = []
        checks = []
        for name, table in tables.items():
            target = self.table(name)
            fields = []
            columns = table["columns"]
            identities = [k for k, c in columns.items() if c["identity"]]
            if len(identities) > 1:
                raise ValueError("Only one AUTO_INCREMENT column is supported per table.")
            for i, (key, col) in enumerate(columns.items()):
                ident = quote(key)
                null = " NULL" if col["nullable"] else " NOT NULL"
                identity = " AUTO_INCREMENT" if col["identity"] else ""
                definition = f"{ident} {col['type']}{null}{identity}"
                if col["primitive"] == "Edm.Boolean":
                    definition += f" CHECK ({ident} IN (0,1))"
                fields.append(definition)
                if col["type"].startswith("datetime") and col["primitive"] == "Edm.DateTimeOffset":
                    extra = f"__odata_offset_{i}"
                    while extra.lower() in {k.lower() for k in columns}:
                        extra = "_" + extra
                    col["offset_column"] = extra
                    col["limitations"].append(
                        "UTC datetime with the original zone in " + extra + "."
                    )
                    fields.append(f"{quote(extra)} varchar(6){null}")
                    fields.append(f"CHECK (({ident} IS NULL) = ({quote(extra)} IS NULL))")
            if table["recursive"]:
                parent, node, ancestor = map(quote, ("@parent", "@node", "@ancestor"))
                fields.append(
                    f"CHECK ({parent}>=0 AND {parent}<{node} AND (({parent}=0 AND {ancestor} IS NULL) OR ({parent}>0 AND {ancestor} IS NOT NULL AND {ancestor}={parent})))"
                )
            if table["key"]:
                fields.append(f"PRIMARY KEY ({names(table['key'])})")
            if identities and table["key"][:1] != identities:
                fields.append(f"INDEX ({names(identities)})")
            fields.extend(f"UNIQUE ({names(keys)})" for keys in table["unique"])
            create.append(
                f"CREATE TABLE {target} ("
                + ", ".join(fields)
                + f") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE={collation};"
            )
            for fk in table["foreign_keys"]:
                parent = self.table(fk["target"])
                links.append(
                    f"ALTER TABLE {target} ADD FOREIGN KEY ({names(fk['columns'])}) REFERENCES {parent} ({names(fk['references'])}) ON DELETE {fk.get('on_delete','NO ACTION')};"
                )
                checks.append(orphan_query(target, parent, fk))
        return "\n".join(create) + "\n", "\n".join(links) + "\n", checks

    def write(self, out: Path, db: sqlite3.Connection, plan: dict, assessment: dict) -> None:
        """Stream values as deterministic SQL using hex for arbitrary text and bytes."""
        schema, links, checks = self.ddl(plan["tables"])
        (out / "schema.sql").write_bytes(schema.encode())
        (out / "constraints.sql").write_bytes(links.encode())
        with (
            (out / "data.sql").open("w", encoding="utf8", newline="\n") as data,
            (out / "values.jsonl").open("w", encoding="utf8", newline="\n") as expected,
        ):
            for name, table in plan["tables"].items():
                if not table["rows"]:
                    continue
                cols = table["columns"]
                zones = {k: v["offset_column"] for k, v in cols.items() if "offset_column" in v}
                prefix = (
                    f"INSERT INTO {self.table(name)} ({names([*cols,*zones.values()])}) VALUES ("
                )
                for (raw,) in db.execute("SELECT v FROM spool WHERE t=? ORDER BY k", (name,)):
                    row = json.loads(raw)
                    parts = [literal(col, row[k]) for k, col in cols.items()]
                    parts.extend(string(offset(row[k]) if row[k] else None) for k in zones)
                    data.write(prefix + ", ".join(parts) + ");\n")
                    expected.write(json.dumps([name, row]) + "\n")
        with (out / "reconstruct.sql").open("wb") as script:
            script.write((schema + links).encode())
            reserved = "__odatasql_fk_guard"
            while reserved in plan["tables"]:
                reserved = "_" + reserved
            guard = self.table(reserved)
            if checks:
                script.write(
                    f"CREATE TEMPORARY TABLE {guard} (valid_ref int CHECK (valid_ref=1)) ENGINE=InnoDB;\n".encode()
                )
            script.write(b"START TRANSACTION;\nSET SESSION foreign_key_checks=0;\n")
            with (out / "data.sql").open("rb") as fragment:
                shutil.copyfileobj(fragment, script)
            script.write(b"SET SESSION foreign_key_checks=1;\n")
            for check in checks:
                script.write(f"INSERT INTO {guard} SELECT NOT EXISTS ({check});\n".encode())
            script.write(b"COMMIT;\n")
            if checks:
                script.write(f"DROP TEMPORARY TABLE {guard};\n".encode())
        publish(out, plan, assessment, self.table, names)
