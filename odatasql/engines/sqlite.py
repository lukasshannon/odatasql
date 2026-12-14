"""Portable SQLite snapshot decisions, metadata tables and verified data transfer."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from xml.etree.ElementTree import Element

from odatasql.engines.sqlserver.values import choose
from odatasql.schema.namespaces import edm_children
from odatasql.sqlite.storage.columns import Column, names, q, text_literal

STORE_NAMES = {"storetype", "storetypename", "columntype", "databasetype", "dbtype"}
TEXT_TYPE = re.compile(
    r"(?:N?(?:VAR)?CHAR|TEXT)(?:\s*\(\s*(?:[1-9][0-9]{0,8}|MAX)\s*\))?", re.I | re.ASCII
)
INTEGER_TYPE = re.compile(r"(?:BIG|SMALL|TINY)?INT(?:EGER)?", re.I | re.ASCII)
LIMITS = [
    "Exact decimal text sorts lexically. Native numeric casts and arithmetic can lose digits.",
    "Timestamp text retains offsets outside canonical keys. Lexical order need not be instant order.",
    "NOCASE folds ASCII only and treats embedded NUL as a terminator. Padding is retained.",
    "Browser clients must read Int64 as bigint or text to avoid JavaScript number rounding.",
]


def store_types(prop: Element) -> list[str]:
    """Collect explicit property-level type hints without treating SQL fragments as DDL."""
    found = {
        v.strip() for k, v in prop.attrib.items() if k.rsplit("}", 1)[-1].lower() in STORE_NAMES
    }
    for annotation in edm_children(prop, "Annotation"):
        if annotation.get("Term", "").rsplit(".", 1)[-1].lower() in STORE_NAMES:
            found.add(annotation.get("String", "").strip())
            found.update((child.text or "").strip() for child in edm_children(annotation, "String"))
    return sorted(found - {""})


def compatible(column: Column, hint: str) -> bool:
    """Allow only declarations with the same storage affinity as the original codec."""
    if column.sql_type == "TEXT" and column.storage["primitive"] == "Edm.String":
        return bool(TEXT_TYPE.fullmatch(hint))
    if column.sql_type == "INTEGER":
        return bool(INTEGER_TYPE.fullmatch(hint))
    return hint.upper() == column.sql_type


def register_text_comparison(
    db: sqlite3.Connection, *, ignore_accents: bool = False, ignore_padding: bool = False
) -> None:
    """Install an optional query-only Unicode approximation on one Python connection."""
    import unicodedata

    def normalized(value: str) -> str:
        text = unicodedata.normalize("NFD", value.casefold())
        if ignore_accents:
            text = "".join(c for c in text if not unicodedata.combining(c))
        return text.rstrip(" ") if ignore_padding else text

    def compare(a: str, b: str) -> int:
        left, right = normalized(a), normalized(b)
        return (left > right) - (left < right)

    db.create_collation("ODATA_UNICODE", compare)


class SQLiteProfile:
    """Apply optional fidelity choices only to the engine-aware SQLite recipe."""

    def __init__(self, assessment: dict, layout: dict, sql: str) -> None:
        self.assessment = assessment
        self.columns: dict[str, dict] = {}
        self.protected: set[tuple[str, str]] = set()
        primary_keys = {}
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(sql)
            occupied = {r[0].casefold() for r in db.execute("SELECT name FROM sqlite_schema")}
            for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
                primary_keys[table] = [
                    r[1]
                    for r in sorted(
                        db.execute(f"PRAGMA table_info({q(table)})"), key=lambda r: r[5]
                    )
                    if r[5]
                ]
                for row in db.execute(f"PRAGMA index_list({q(table)})"):
                    self.protected.update(
                        (table, c[2]) for c in db.execute(f"PRAGMA index_info({q(row[1])})")
                    )
                for fk in db.execute(f"PRAGMA foreign_key_list({q(table)})"):
                    self.protected.update(((table, fk[3]), (fk[2], fk[4])))
        prefix = "__odatasql_"
        while any(name.startswith(prefix) for name in occupied):
            prefix = "_" + prefix
        self.tables = {kind: prefix + kind for kind in ("provenance", "columns", "probes")}
        self.spellings: dict[str, dict] = {}
        for entity in layout["entities"].values():
            fields = entity["properties"]
            original = [k for k, f in fields.items() if f.get("key_codec")]
            if original and entity["key"] and all(k in fields for k in entity["key"]):
                if primary_keys[entity["table"]] != [fields[k]["column"] for k in entity["key"]]:
                    continue
                self.spellings[entity["table"]] = {
                    "table": prefix + "original_" + str(len(self.spellings) + 1),
                    "keys": [fields[k]["column"] for k in entity["key"]],
                    "fields": {k: fields[k]["column"] for k in original},
                }
        self.configure(assessment, layout)

    def configure(self, assessment: dict, layout: dict) -> None:
        """Select portable comparisons after the last service observation."""
        self.assessment = assessment
        behavior = assessment.get("behavior", {})
        probes = behavior.get("probes", [])
        observed = {p["id"]: p["result"] for p in probes if p["outcome"] == "observed"}
        self.nocase: set[str] = set()
        if (
            observed.get("case") is True
            and observed.get("accent") is False
            and observed.get("trailing_space") is False
            and observed.get("mixed_case_order") is False
        ):
            for container in layout["entity_containers"].values():
                source = container["resources"].get(probes[0]["set"])
                if source and source["kind"] == "EntitySet":
                    self.nocase.add(layout["entities"][source["entity_type"]]["table"])

    def original_ddl(self, table: str, *, staging: bool = False) -> str:
        """Retain wire spellings alongside canonical composite keys in typed columns."""
        spec = self.spellings[table]
        keys = spec["keys"]
        local = names(f"k{i}" for i in range(len(keys)))
        columns = [f"k{i} ANY NOT NULL" for i in range(len(keys))]
        columns.extend(f"{q('source_'+name)} TEXT" for name in spec["fields"].values())
        columns.append(f"PRIMARY KEY ({local})")
        if not staging:
            columns.append(
                f"FOREIGN KEY ({local}) REFERENCES {q(table)} ({names(keys)}) ON DELETE CASCADE"
            )
        return (
            f"CREATE TABLE {q(spec['table'])} (" + ", ".join(columns) + ") STRICT, WITHOUT ROWID;"
        )

    def save_original(self, db: sqlite3.Connection, table: str, row: dict, encoded: dict) -> None:
        """Save only key and reference fields whose SQLite codec normalizes the spelling."""
        if spec := self.spellings.get(table):
            values = [encoded[key] for key in spec["keys"]]
            values.extend(str(row[k]) if row.get(k) is not None else None for k in spec["fields"])
            params = ", ".join("?" for _ in values)
            db.execute(f"INSERT INTO {q(spec['table'])} VALUES ({params})", values)

    def declarations(
        self, table: str, descriptors: list[tuple[Column, Element, bool]], *, generated: bool
    ) -> tuple[list[str], bool]:
        """Keep STRICT unless a compatible non-core store name needs explicit storage checks."""
        hints = [store_types(prop) for _, prop, _ in descriptors]
        allow_aliases = not generated and all(col.sql_type != "ANY" for col, _, _ in descriptors)
        selected = []
        for (col, _, _), options in zip(descriptors, hints, strict=True):
            if len(options) == 1 and compatible(col, options[0]) and allow_aliases:
                selected.append(options[0])
            else:
                selected.append(col.sql_type)
        strict = all(
            t.upper() in {"TEXT", "INTEGER", "INT", "BLOB", "REAL", "ANY"} for t in selected
        )
        definitions = []
        for (col, prop, default), options, declared in zip(
            descriptors, hints, selected, strict=True
        ):
            primitive = col.storage["primitive"]
            comparison = "BINARY"
            if (
                table in self.nocase
                and primitive == "Edm.String"
                and (table, col.name) not in self.protected
                and not col.key_codec
                and not edm_children(prop, "Annotation")
            ):
                comparison = "NOCASE"
            checks = col.checks.copy()
            storage = col.sql_type
            if not strict:
                key = q(col.name)
                checks.append(f"({key} IS NULL OR typeof({key})='{storage.lower()}')")
            sql_type = storage if declared == storage else q(declared)
            if comparison == "NOCASE":
                sql_type += " COLLATE NOCASE"
            definitions.append(
                replace(col, sql_type=sql_type, checks=checks).definition(include_default=default)
            )
            source = {
                "status": (
                    "observed" if len(options) == 1 else "conflicting" if options else "unknown"
                ),
                "types": options,
            }
            decision = {
                "source_store": source,
                "declared_type": declared,
                "affinity": storage if storage != "ANY" else "NONE",
                "representation": col.storage["format"],
                "primitive": primitive,
                "collation": comparison if storage == "TEXT" else None,
                "source_constraints": {
                    k: v
                    for k, v in prop.attrib.items()
                    if k
                    in {"Nullable", "Precision", "Scale", "MaxLength", "FixedLength", "Unicode"}
                },
                "target_constraints": {
                    "storage": "STRICT" if strict else "typeof",
                    "required": col.required,
                    "checks": len(checks),
                },
            }
            if not strict:
                decision["target_constraints"]["storage_class"] = storage.lower()
            if primitive == "Edm.Boolean":
                decision["target_constraints"]["allowed_integers"] = [0, 1]
            if "minimum" in col.storage:
                decision["edm_range"] = [col.storage["minimum"], col.storage["maximum"]]
            if options and declared not in options:
                decision["fallback"] = (
                    "Ambiguous or incompatible declaration, or STRICT required by another column."
                )
            if comparison == "NOCASE":
                decision["comparison_basis"] = "Service literal probes. ASCII approximation only."
            self.columns.setdefault(table, {})[col.name] = decision
        return definitions, strict

    def finish(self, sql: str, report: dict) -> str:
        """Include typed provenance tables in the same transaction as the generated schema."""
        for entry in [*report["entities"].values(), *report["collections"]]:
            table = entry.get("table") or entry["collection_table"]
            for field in entry.get("properties", entry.get("item_properties", {})).values():
                decision = self.columns[table][field["column"]]
                if decision["source_store"]["status"] == "unknown" and self.assessment[
                    "source_engine"
                ]["name"] in {"sqlserver", "azure-sql"}:
                    candidate = choose(field, key=False)
                    if candidate["status"] == "inferred" and not candidate["limitations"]:
                        decision["source_store"] = {
                            "status": "inferred",
                            "types": [candidate["type"]],
                            "basis": "Selected engine and EDM domain, unverified",
                        }
                field["storage"].update(decision)
                field["sqlite_type"] = decision["declared_type"]
        profile = {
            "original_values": self.spellings,
            "metadata_tables": self.tables,
            "columns": self.columns,
            "limitations": LIMITS,
        }
        self.assessment["sqlite_profile"] = profile
        report["provenance"] = self.assessment
        report["summary"]["sqlite_tables"] += len(self.tables) + len(self.spellings)
        report["summary"]["sqlite_foreign_keys"] += len(self.spellings)
        info, cols, probes = map(q, self.tables.values())
        ddl = [
            f"CREATE TABLE {info} (name TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT, WITHOUT ROWID;",
            f"CREATE TABLE {cols} (table_name TEXT, column_name TEXT, primitive TEXT NOT NULL, source_status TEXT NOT NULL, source_type TEXT, declared_type TEXT NOT NULL, affinity TEXT NOT NULL, representation TEXT NOT NULL, collation_name TEXT, PRIMARY KEY(table_name,column_name)) STRICT, WITHOUT ROWID;",
            f"CREATE TABLE {probes} (id TEXT PRIMARY KEY, outcome TEXT NOT NULL, attempts INTEGER NOT NULL, observed INTEGER, target INTEGER, comparison TEXT) STRICT, WITHOUT ROWID;",
        ]
        ddl.extend(self.original_ddl(t) for t in self.spellings)
        facts = {
            "source_engine": self.assessment["source_engine"]["name"],
            "target": "sqlite",
            "schema_origin": "OData",
            "source_status": self.assessment["source_engine"]["status"],
            **{"limitation." + str(i): v for i, v in enumerate(LIMITS)},
        }
        for name, digest in report["input_sha256"].items():
            if isinstance(digest, dict):
                for i, value in enumerate(digest.values()):
                    facts[f"input_sha256.{name}.{i}"] = value
            else:
                facts[f"input_sha256.{name}"] = digest
        for fact in self.assessment["evidence"]:
            facts["evidence." + fact["id"]] = fact["reason"]
        for key, value in sorted(facts.items()):
            ddl.append(f"INSERT INTO {info} VALUES ({text_literal(key)}, {text_literal(value)});")
        for table, fields in self.columns.items():
            for name, col in fields.items():
                source = col["source_store"]
                values = [
                    table,
                    name,
                    col["primitive"],
                    source["status"],
                    " | ".join(source["types"]) or None,
                    col["declared_type"],
                    col["affinity"],
                    col["representation"],
                    col["collation"],
                ]
                ddl.append(
                    f"INSERT INTO {cols} VALUES ("
                    + ", ".join(text_literal(v) if v is not None else "NULL" for v in values)
                    + ");"
                )
        behavior = self.assessment.get("behavior", {})
        results = {row["id"]: row for row in behavior.get("verification", [])}
        observations = list(behavior.get("probes", []))
        if "nulls_first" in results:
            observations.append(
                {
                    "id": "nulls_first",
                    "outcome": "derived",
                    "requests": 0,
                    "result": behavior["nulls_first"],
                }
            )
        for item in observations:
            check = results.get(item["id"], {})
            values = [
                item["id"],
                item["outcome"],
                item["requests"],
                item.get("result"),
                check.get("target"),
                check.get("status"),
            ]
            ddl.append(
                f"INSERT INTO {probes} VALUES ("
                + ", ".join(
                    (
                        text_literal(v)
                        if isinstance(v, str)
                        else str(int(v)) if v is not None else "NULL"
                    )
                    for v in values
                )
                + ");"
            )
        body, end, _ = sql.rpartition("COMMIT;")
        if not end:
            raise ValueError("Expected transactional schema.")
        return body + "\n".join(ddl) + "\n\nCOMMIT;\n"


def transfer(
    source: Path, target: Path, sql: str, loaded: list[dict], profile: SQLiteProfile
) -> None:
    """Copy validated entity rows into the final layout and compare storage classes and values."""
    with closing(sqlite3.connect(target)) as db:
        db.executescript(sql)
        db.execute("ATTACH DATABASE ? AS original", (str(source),))
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        copies = list(loaded)
        for item in loaded:
            if spec := profile.spellings.get(item["table"]):
                copies.append({"table": spec["table"], "rows": item["rows"]})
        for item in copies:
            table = q(item["table"])
            fields = [row[1] for row in db.execute(f"PRAGMA main.table_info({table})")]
            columns = names(fields)
            db.execute(
                f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM original.{table}"
            )
            info = db.execute(f"PRAGMA main.table_info({table})")
            order = names(r[1] for r in sorted(info, key=lambda r: r[5]) if r[5])
            source_rows = db.execute(f"SELECT {columns} FROM original.{table} ORDER BY {order}")
            target_rows = db.execute(f"SELECT {columns} FROM main.{table} ORDER BY {order}")
            count = 0
            for before, after in zip(source_rows, target_rows, strict=True):
                if before != after or any(
                    type(a) is not type(b) for a, b in zip(before, after, strict=True)
                ):
                    raise ValueError("SQLite snapshot transfer changed stored values.")
                count += 1
            if count != item["rows"]:
                raise ValueError("SQLite snapshot transfer changed row counts.")
        if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
            "PRAGMA integrity_check"
        ).fetchone() != ("ok",):
            raise ValueError("SQLite snapshot failed integrity checks.")
        db.commit()
