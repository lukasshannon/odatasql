"""Build native table models from the compiler's verified relational layout."""

import sqlite3
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing

from odatasql.sqlite.storage.columns import q

from .declarations import Declarations


def tables_from_layout(
    db: sqlite3.Connection, report: dict, choose: Callable[..., dict], *, delete_actions: bool
) -> dict:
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
        for number, _, target, child, parent, _, action, _ in db.execute(
            f"PRAGMA foreign_key_list({q(name)})"
        ):
            link = links.setdefault(number, {"target": target, "columns": [], "references": []})
            if delete_actions and action in {"CASCADE", "SET NULL", "RESTRICT"}:
                link["on_delete"] = action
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


def align_keys(tables: dict, *, resolve: Callable[[list[dict], dict], str]) -> None:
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
        root = {**root, "type": resolve(members, root)}
        for col in members:
            if col["type"] != root["type"]:
                col["limitations"].append("Storage aligned with referenced key.")
                col["type"] = root["type"]
            if col["path"] is None:
                col["primitive"] = root["primitive"]


def native_plan(
    sql: str, report: dict, dialect: str, schema: str, choose: Callable[..., dict]
) -> dict:
    """Resolve physical columns and keys once with the target's type selector."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        tables = tables_from_layout(
            db,
            report,
            choose,
            delete_actions=dialect in ("postgresql", "mysql", "mariadb", "oracle", "hana"),
        )
    declarations = Declarations(report["source"])
    owners = {}
    for entity, spec in report["entities"].items():
        table = tables[spec["table"]]
        table["entity_type"] = entity
        for col in table["columns"].values():
            if col["path"] is not None:
                declarations.attach(col, entity, col["path"])
        owners[spec["table"]] = entity
    for collection in report["collections"]:
        if collection["owner_table"] not in owners:
            continue
        for col in tables[collection["collection_table"]]["columns"].values():
            if col["path"]:
                suffix = col["path"].removeprefix("value")
                declarations.attach(
                    col, owners[collection["owner_table"]], collection["property"] + suffix
                )
    return {
        "dialect": dialect,
        "schema": schema,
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
            (
                "Direct CASCADE and SET NULL actions are retained. Other actions use NO ACTION. SQLite views and triggers are not translated."
                if dialect == "oracle"
                else (
                    "Direct CASCADE, SET NULL and RESTRICT actions are retained. SET DEFAULT and trigger-based actions use NO ACTION. SQLite views and triggers are not translated."
                    if dialect in ("postgresql", "mysql", "mariadb", "hana")
                    else "Foreign keys use NO ACTION. SQLite triggers, views and application obligations are not translated."
                )
            ),
            "Target database collation governs comparisons. Source snapshot isolation is unverified.",
        ],
    }
