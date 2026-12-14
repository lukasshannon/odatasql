"""Read OData pages or local per-set streams and project typed relational rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from urllib.parse import quote

from odatasql.capture.json_input import decode_capture_json
from odatasql.http import RequestOptions
from odatasql.populate import (
    CollectionPaging,
    identity,
    inferred_keys,
    open_transport,
    population_source,
    resolve_keys,
    validate_transport,
)
from odatasql.population_reporting import PopulationMetrics
from odatasql.sqlite.model import Model


def resources(report: dict) -> dict:
    """Require unambiguous routes and reject layouts needing extra record sources."""
    sets: dict = {}
    occupied = set()
    for container in report["entity_containers"].values():
        for name, resource in container["resources"].items():
            if resource["kind"] == "Singleton":
                raise ValueError("Singleton rows require a separate source. Generate schema only.")
            if resource["kind"] != "EntitySet":
                continue
            entity = report["entities"][resource["entity_type"]]
            if (
                not name.isidentifier()
                or entity["table"] in occupied
                or name in sets
                or not entity["key"]
                or entity.get("open_type")
                or entity.get("base_type")
            ):
                raise ValueError(
                    f"{name}: data requires an unambiguous closed, keyed root set without inheritance."
                )
            sets[name] = entity
            occupied.add(entity["table"])
    if not sets or any("link_table" in r for r in report["relationships"]):
        raise ValueError("Data extraction requires root sets without navigation link tables.")
    if any(item["owner_table"] not in occupied for item in report["collections"]):
        raise ValueError("Nested collections require a separate source.")
    return sets


def records(
    metadata: Path,
    report: dict,
    legacy: bool,
    rows: Path | None,
    service_url: str | None,
    options: RequestOptions,
    delay: float,
    budget: int | None,
    page_size: int | None,
    metrics: PopulationMetrics,
) -> Generator[tuple[str, dict, dict]]:
    """Reuse the paced loader, including inferred-key expansion, with no extra sampling."""
    sets = resources(report)
    if rows is not None:
        for name, entity in sorted(sets.items()):
            with (rows / (name + ".jsonl")).open("rb") as stream:
                for index, line in enumerate(stream, 1):
                    try:
                        row = decode_capture_json(line, "record", exact_numbers=True)
                        if not isinstance(row, dict):
                            raise ValueError
                    except (ValueError, ArithmeticError):
                        raise ValueError(f"{name}: invalid JSON at row {index}.") from None
                    yield entity["table"], row, {}
        return
    uri, _ = population_source(metadata, service_url)
    validate_transport(uri, options, delay, budget)
    base = uri.removesuffix("$metadata")
    paging = CollectionPaging(page_size, (), "fail", {})
    unresolved: list[dict] = []
    plans = inferred_keys(report, list(sets.items()), unresolved=unresolved)
    with open_transport(options, delay, budget, metrics=metrics) as http:
        references, observed = resolve_keys(
            http, base, plans, 1000, legacy=legacy, paging=paging, unresolved=unresolved
        )
        for name, entity in sorted(sets.items()):
            table = entity["table"]
            generated: dict[str, object] = {
                column: None
                for plan in plans
                if plan.dependent["table"] == table
                for column, _ in plan.columns
            }
            generated.update(
                {
                    col: None
                    for item in unresolved
                    if item["table"] == table
                    for col in item["columns"]
                }
            )
            seen = set()
            for _, _, row in paging.rows(
                http, base + quote(name, safe=""), 1000, name, entity, legacy=legacy
            ):
                values = generated.copy()
                if table in references or table in observed:
                    try:
                        key = identity(entity, row, legacy=legacy)
                    except (ValueError, TypeError, ArithmeticError, KeyError):
                        raise ValueError(f"{name}: invalid relationship key.") from None
                    seen.add(key)
                    values.update(references.get(table, {}).get(key, {}))
                if metrics.observe_row:
                    metrics.observe_row(name, row)
                yield table, row, values
            if table in observed and seen != observed[table]:
                raise ValueError(f"{name}: entity keys changed during extraction.")
    report["requests_used"] = http.requests
    report["unresolved_relationships"] = unresolved


def member(row: dict, path: str) -> object:
    """Read a structural path, preserving an absent parent separately from missing fields."""
    value: object = row
    for part in path.split("/"):
        if part == "@present":
            return value is not None
        if value is None:
            return None
        if not isinstance(value, dict) or part not in value:
            raise ValueError("Missing structural property")
        value = value[part]
    return value


def project(
    model: Model,
    table: dict,
    row: dict,
    generated: dict,
    legacy: bool,
    encode: Callable[..., str | None],
) -> dict:
    """Produce one physical row, validating every column against its EDM primitive."""
    result = {}
    for name, column in table["columns"].items():
        try:
            if name in generated:
                raw = generated[name]
            elif column["path"]:
                raw = member(row, column["path"])
            else:
                raw = row[name]
            if raw is not None and "enum" in column:
                raw = model.enums[column["enum"]].to_sql(raw)
            result[name] = encode(column, raw, legacy=legacy)
        except (ValueError, TypeError, KeyError, ArithmeticError, AttributeError):
            raise ValueError(
                f"Cannot preserve column {name}. Check its type, nullability and source presence."
            ) from None
    return result


def collection_rows(items: list, collection: dict) -> Iterator[tuple[object, dict]]:
    """Assign deterministic owner-local identities to recursive collection nodes."""
    rule = collection.get("recursion")
    if not rule:
        for ordinal, item in enumerate(items):
            yield item, {collection["position"]: str(ordinal)}
        return
    stack = [(0, "", iter(enumerate(items)))]
    node = 0
    while stack:
        parent, branch, children = stack[-1]
        pair = next(children, None)
        if pair is None:
            stack.pop()
            continue
        ordinal, item = pair
        node += 1
        yield item, {
            collection["position"]: str(ordinal),
            rule["node_column"]: str(node),
            rule["parent_column"]: str(parent),
            rule["member_column"]: branch,
            "@ancestor": str(parent) if parent else None,
        }
        if item is not None:
            for name in reversed(rule["members"]):
                nested = member(item, name)
                if not isinstance(nested, list):
                    raise ValueError("Expected recursive child collection.")
                stack.append((node, name, iter(enumerate(nested))))


def stage(
    db: sqlite3.Connection,
    model: Model,
    plan: dict,
    report: dict,
    records: Iterator[tuple[str, dict, dict]],
    legacy: bool,
    encode: Callable[..., str | None],
) -> None:
    """Sort by key on disk while detecting required column-wide lossless fallbacks."""
    tables = plan["tables"]
    db.execute("CREATE TABLE spool(t TEXT,k TEXT,v TEXT,PRIMARY KEY(t,k)) WITHOUT ROWID")

    def store(name: str, values: dict) -> None:
        table = tables[name]
        key = json.dumps([values[col] for col in table["key"]])
        try:
            db.execute("INSERT INTO spool VALUES(?,?,?)", (name, key, json.dumps(values)))
        except sqlite3.IntegrityError:
            raise ValueError("Duplicate entity key.") from None
        table["rows"] += 1

    for name, row, generated in records:
        try:
            # Refuse polymorphic payloads before projecting away subtype-only fields.
            actual = row.get("@odata.type") or row.get("@type") or row.get("odata.type")
            if legacy and isinstance(row.get("__metadata"), dict):
                actual = actual or row["__metadata"].get("type")
            if actual and str(actual).removeprefix("#") != tables[name]["entity_type"]:
                raise ValueError("Runtime entity type differs from the declared set type.")
            values = project(model, tables[name], row, generated, legacy, encode)
            store(name, values)
            for collection in report["collections"]:
                if collection["owner_table"] != name:
                    continue
                items = member(row, collection["property"])
                if items is None and "/" in collection["property"]:
                    continue
                if not isinstance(items, list):
                    raise ValueError("Expected collection items.")
                child = collection["collection_table"]
                keys = {dest: values[src] for dest, src in collection["owner_reference"]}
                target = tables[child]
                item_fields = {k: v for k, v in target["columns"].items() if v["path"]}
                for item, position in collection_rows(items, collection):
                    output = project(
                        model, {"columns": item_fields}, {"value": item}, {}, legacy, encode
                    )
                    output.update(keys)
                    output.update(position)
                    store(child, output)
        except (KeyError, TypeError, ArithmeticError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "Unsupported record shape"
            raise ValueError(f"{name} row {tables[name]['rows']+1}: {reason}") from None
    db.commit()
