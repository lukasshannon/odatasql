"""Locate SQLite constraint failures without retaining row values in diagnostics."""

import re
import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from odatasql.sqlite.storage.columns import q


class PopulationRowError(ValueError):
    """A row failed validation or an enforced SQLite constraint."""

    def __init__(self, detail: dict) -> None:
        self.detail = detail
        kind = detail["constraint"].replace("_", " ").upper()
        super().__init__(
            f"{detail['table']}: {kind} at page {detail['page']}, row {detail['row']}."
        )


def row_issue(table: str, page: int | None, row: int | None, kind: str, columns: list[str]) -> dict:
    """Return schema identifiers and a one-based input position only."""
    return {"table": table, "page": page, "row": row, "constraint": kind, "columns": columns}


def sqlite_issue(
    exc: sqlite3.IntegrityError, table: str, values: dict[str, object]
) -> tuple[str, list[str]]:
    """Classify an INSERT error from its extended code and known schema names."""
    kind = getattr(exc, "sqlite_errorname", "")
    detail = str(exc).partition(": ")[2]
    if kind in {
        "SQLITE_CONSTRAINT_PRIMARYKEY",
        "SQLITE_CONSTRAINT_UNIQUE",
        "SQLITE_CONSTRAINT_NOTNULL",
    }:
        reported = detail.removeprefix(table + ".").split(", " + table + ".")
        columns = reported if all(column in values for column in reported) else []
        return ("not_null" if kind == "SQLITE_CONSTRAINT_NOTNULL" else "unique"), columns
    if kind == "SQLITE_CONSTRAINT_CHECK":
        # Ignore SQL string literals. Only known quoted identifiers may become report columns.
        identifiers = set(re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"", detail))
        columns = [column for column in values if column == detail or q(column) in identifiers]
        for column in columns:
            value = values[column]
            if not isinstance(value, (str, bytes)):
                continue
            measure = re.escape(f"length({q(column)})")
            match = re.search(measure + r"(?: END\))? (<=|=) ([0-9]+)\b", detail)
            if match:
                operator, maximum = match.groups()
                if len(value) > int(maximum) or operator == "=" and len(value) != int(maximum):
                    return "length", [column]
            if re.search(measure + r"(?: END\))? IS NULL\b", detail):
                return "length", [column]
        return "check", columns
    if kind == "SQLITE_CONSTRAINT_FOREIGNKEY":
        return "foreign_key", []
    if kind == "SQLITE_CONSTRAINT_TRIGGER":
        columns = [
            column
            for column in values
            if str(exc)
            in (f"{table}.{column} requires ASCII", f"{table}.{column} violates AllowedValues")
        ]
        return "check", columns
    return "constraint", []


def skipped_set_summary(skipped: list[dict]) -> dict:
    """Aggregate set outcomes while preserving the existing individual entries."""
    causes: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    for entry in skipped:
        cause = entry.get("category", entry["reason"])
        causes[cause] += 1
        if "http_status" in entry:
            statuses[str(entry["http_status"])] += 1
    return {"by_cause": dict(causes), "by_http_status": dict(statuses)}


@dataclass(frozen=True)
class ForeignKeyViolation:
    """An unresolved foreign key with a predicate for the offending child rows."""

    table: str
    predicate: str
    issues: list[dict]


class ForeignKeyPositions:
    """Keep encoded lookup keys private to staging and preserve them for resumable loads."""

    def __init__(
        self, db: sqlite3.Connection, sets: list[tuple[str, dict]], *, durable: bool = False
    ) -> None:
        self.db = db
        self.schema = "main" if durable else "temp"
        self.tables: dict[str, tuple[str, list[str]]] = {}
        for index, (_, entity) in enumerate(sets):
            table = entity["table"]
            if not db.execute(f"PRAGMA main.foreign_key_list({q(table)})").fetchone():
                continue
            name = q(f"@population/positions/{index}")
            keys = [q(entity["properties"][key]["column"]) for key in entity["key"]]
            projection = ", ".join(f"{key} AS k{i}" for i, key in enumerate(keys))
            db.execute(
                f"CREATE TABLE IF NOT EXISTS {self.schema}.{name} "
                f"AS SELECT {projection}, 0 AS page, 0 AS row_index "
                f"FROM main.{q(table)} WHERE 0"
            )
            indexed = ", ".join(f"k{i}" for i in range(len(keys)))
            db.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {self.schema}.{q(f'@population/position-index/{index}')} "
                f"ON {name} ({indexed})"
            )
            self.tables[table] = (name, keys)

    def record(self, table: str, key: tuple, page: int, row: int) -> None:
        """Associate a committed insert with its source position within the set savepoint."""
        if table in self.tables:
            name, _ = self.tables[table]
            params = (*key, page, row)
            self.db.execute(
                f"INSERT INTO {self.schema}.{name} VALUES ({', '.join('?' for _ in params)})",
                params,
            )

    def violations(self) -> list[ForeignKeyViolation]:
        """Resolve deferred SQLite violations to FK columns and original positions."""
        failed = sorted(
            {
                (table, parent, index)
                for table, _, parent, index in self.db.execute("PRAGMA main.foreign_key_check")
            }
        )
        result = []
        for table, parent, index in failed:
            pairs = [
                (child, target)
                for fk, _, _, child, target, *_ in self.db.execute(
                    f"PRAGMA main.foreign_key_list({q(table)})"
                )
                if fk == index
            ]
            columns = [child for child, _ in pairs]
            ready = " AND ".join(f"child.{q(child)} IS NOT NULL" for child in columns)
            match = " AND ".join(
                f"parent.{q(target)} = +child.{q(child)}" for child, target in pairs
            )
            where = (
                f"{ready} AND NOT EXISTS (SELECT 1 FROM main.{q(parent)} AS parent WHERE {match})"
            )
            positions: Iterable[tuple[int | None, int | None]]
            if table in self.tables:
                temp, keys = self.tables[table]
                join = " AND ".join(f"child.{key} = location.k{i}" for i, key in enumerate(keys))
                positions = self.db.execute(
                    f"SELECT location.page, location.row_index FROM main.{q(table)} AS child "
                    f"LEFT JOIN {self.schema}.{temp} AS location ON {join} WHERE {where} "
                    "ORDER BY location.page, location.row_index"
                )
            else:
                positions = iter([(None, None)])
            issues = [
                row_issue(table, page, row, "foreign_key", columns) for page, row in positions
            ]
            if not issues:
                issues = [row_issue(table, None, None, "foreign_key", columns)]
            result.append(ForeignKeyViolation(table, where, issues))
        return result

    def remove_positions(self) -> None:
        """Remove staging-only lookup tables from a copy prepared for publication."""
        for table, _ in self.tables.values():
            self.db.execute(f"DROP TABLE {self.schema}.{table}")
