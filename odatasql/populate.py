"""Load paged JSON entity sets into a new SQLite database using a verified capture."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from getpass import getpass
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit

import requests

from odatasql.capture.generic import inventory
from odatasql.capture.json_input import decode_capture_json
from odatasql.capture.manifest import METADATA_FILE, metadata_source, read_manifest
from odatasql.edm import PRIMITIVES, Binary, Spatial, Stream
from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.storage.columns import CANONICAL_KEY_TYPES, q


def page_rows(session: requests.Session, url: str, limit: int) -> Iterator[dict]:
    """Follow opaque continuations on the same collection route without redirecting."""
    original = urlsplit(url)
    seen: set[str] = set()
    for _ in range(limit):
        target = urlsplit(url)
        if (target.scheme, target.netloc, target.path) != (
            original.scheme,
            original.netloc,
            original.path,
        ) or target.fragment:
            raise ValueError("The continuation points outside its entity-set route.")
        if url in seen:
            raise ValueError("The service repeated a continuation URL.")
        seen.add(url)
        with session.get(url, timeout=(15, 60), allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError(f"Entity-set request returned HTTP {response.status_code}.")
            page = decode_capture_json(response.content, "Entity-set response", exact_numbers=True)
        if not isinstance(page, dict):
            raise ValueError("Expected an OData JSON entity-set response.")
        if isinstance(page.get("d"), dict):
            page = page["d"]
            rows = page.get("results")
            links = ["__next"] if "__next" in page else []
        else:
            rows = page.get("value")
            links = [
                key for key in ("@odata.nextLink", "@nextLink", "odata.nextLink") if key in page
            ]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Expected a collection of OData entity records.")
        yield from rows
        if not links:
            return
        if len(links) != 1 or not isinstance(page[links[0]], str) or not page[links[0]].strip():
            raise ValueError("Invalid OData collection continuation.")
        url = urljoin(url, page[links[0]])
    raise ValueError("Entity-set page limit reached before the last page.")


def flat_records(report: dict, declarations: list[dict]) -> list[tuple[str, dict]]:
    """Check that each source entity set has a complete scalar write mapping."""
    if report["collections"] or report["structured_properties"] or report["shared_entity_set_keys"]:
        raise ValueError("Population currently requires flat scalar entities with unscoped keys.")
    if any("link_table" in relation for relation in report["relationships"]):
        raise ValueError("Population does not yet support relationship link tables.")
    containers = report["entity_containers"]
    sets: list[tuple[str, dict]] = []
    tables: set[str] = set()
    for resource in declarations:
        name, entity = resource["name"], report["entities"][resource["entity_type"]]
        if not resource["root_collection"]:
            raise ValueError("Population requires unambiguous root entity sets.")
        if entity.get("base_type") or entity.get("open_type") or not entity.get("key"):
            raise ValueError(
                f"{name}: population requires a closed keyed entity without inheritance."
            )
        if entity.get("write_tables", [entity["table"]]) != [entity["table"]]:
            raise ValueError(f"{name}: population requires a single write table.")
        for field in entity["properties"].values():
            primitive = PRIMITIVES.get(field["type"])
            if primitive is None or issubclass(primitive, (Spatial, Stream)):
                raise ValueError(f"{name}: unsupported population type {field['type']}.")
        if entity["table"] in tables:
            raise ValueError("Population requires one entity set per write table.")
        tables.add(entity["table"])
        sets.append((name, entity))
    if not sets or any(
        item["kind"] == "Singleton"
        for container in containers.values()
        for item in container["resources"].values()
    ):
        raise ValueError("Population requires entity sets without singleton bindings.")
    return sets


def verbose_datetime(value: str) -> str:
    """Decode a legacy JSON DateTime into ISO calendar text."""
    match = re.fullmatch(r"/Date\((-?[0-9]{1,16})([+-][0-9]{4})?\)/", value)
    if match is None:
        raise ValueError("Invalid verbose JSON DateTime.")
    ticks, offset = match.groups()
    try:
        timestamp = datetime(1970, 1, 1) + timedelta(
            milliseconds=int(ticks), minutes=int(offset or "0")
        )
    except OverflowError as exc:
        raise ValueError("Verbose JSON DateTime is outside the supported calendar range.") from exc
    return timestamp.isoformat(timespec="milliseconds")


def encode_field(field: dict, value: object, *, legacy: bool) -> object:
    """Encode a wire value using the column's primitive and key codec."""
    if value is None:
        return None
    primitive = PRIMITIVES[field["type"]]
    if primitive is Binary:
        if not isinstance(value, str):
            raise ValueError("Expected an encoded binary string.")
        decoder = Binary.from_base64 if legacy else Binary.from_base64url
        return decoder(value)
    if (
        legacy
        and field["type"] == "Edm.DateTime"
        and isinstance(value, str)
        and value.startswith("/Date(")
    ):
        value = verbose_datetime(value)
    if field.get("key_codec") and issubclass(primitive, CANONICAL_KEY_TYPES):
        return primitive.to_sql_key(value)  # type: ignore[arg-type]
    if isinstance(value, Decimal) and field["type"] in ("Edm.Single", "Edm.Double"):
        value = str(value)
    return primitive.to_sql(value)


def identity(entity: dict, record: dict, *, legacy: bool) -> tuple:
    """Compute a normalized identity for matching root rows and navigations."""
    if any(key not in record or record[key] is None for key in entity["key"]):
        raise ValueError("An entity record is missing a key value.")
    return tuple(
        encode_field(entity["properties"][key], record[key], legacy=legacy) for key in entity["key"]
    )


@dataclass
class InferredForeignKey:
    """An expanded navigation that supplies one generated foreign key."""

    dependent: dict
    principal: dict
    columns: list[tuple[str, str]]
    source_route: str
    navigation: str
    source_role: str
    collection: bool

    def targets(self, session: requests.Session, url: str, row: dict, limit: int) -> Iterator[dict]:
        """Read expanded records, including a continuation scoped to this navigation."""
        if self.navigation not in row:
            raise ValueError(f"The service omitted expanded navigation {self.navigation}.")
        value = row[self.navigation]
        links = [
            row[self.navigation + suffix]
            for suffix in ("@odata.nextLink", "@nextLink", "odata.nextLink")
            if self.navigation + suffix in row
        ]
        if isinstance(value, dict) and self.collection and "results" in value:
            if "__next" in value:
                links.append(value["__next"])
            value = value["results"]
        if not self.collection:
            if (
                links
                or (value is not None and not isinstance(value, dict))
                or (isinstance(value, dict) and "__deferred" in value)
            ):
                raise ValueError(f"Expected an expanded scalar navigation {self.navigation}.")
            if value is not None:
                yield value
            return
        if not isinstance(value, list) or not all(isinstance(r, dict) for r in value):
            raise ValueError(f"Expected an expanded collection {self.navigation}.")
        yield from value
        if not links:
            return
        if len(links) != 1 or not isinstance(links[0], str) or not links[0].strip():
            raise ValueError("Invalid expanded collection continuation.")
        continuation = urljoin(url, links[0])
        source, target = urlsplit(url), urlsplit(continuation)
        route = re.escape(source.path) + r"\([^/]+\)/" + re.escape(self.navigation)
        if (source.scheme, source.netloc) != (target.scheme, target.netloc) or not re.fullmatch(
            route, target.path
        ):
            raise ValueError("The continuation points outside the expanded navigation route.")
        yield from page_rows(session, continuation, limit)


def inferred_keys(report: dict, sets: list[tuple[str, dict]]) -> list[InferredForeignKey]:
    """Select a usable expansion direction for each inferred foreign key."""
    routes = {entity["table"]: name for name, entity in sets}
    result = []
    for relation in report["relationships"]:
        if relation["mapping"] != "inferred":
            if relation.get("inferred_key_columns"):
                raise ValueError("Population does not yet support partially inferred foreign keys.")
            continue
        principal_type, dependent_type = relation["principal"], relation["dependent"]
        candidates = []
        for source, role in relation["navigation_sources"].items():
            owner = dependent_type if role == "dependent" else principal_type
            if source.startswith(owner + ".") and source.removeprefix(owner + ".").isidentifier():
                candidates.append((role, owner, source.removeprefix(owner + ".")))
        if not candidates:
            raise ValueError(f"No root navigation can resolve relationship {relation['id']}.")
        role, owner, navigation = min(candidates)
        source_table = report["entities"][owner]["table"]
        if source_table not in routes:
            raise ValueError(f"No root entity set can resolve relationship {relation['id']}.")
        result.append(
            InferredForeignKey(
                report["entities"][dependent_type],
                report["entities"][principal_type],
                relation["sql_columns"],
                routes[source_table],
                navigation,
                role,
                relation["multiplicities"][0 if role == "dependent" else 1] == "*",
            )
        )
    return result


def resolve_keys(
    session: requests.Session,
    base: str,
    plans: list[InferredForeignKey],
    limit: int,
    *,
    legacy: bool,
) -> tuple[dict[str, dict[tuple, dict[str, object]]], dict[str, set[tuple]]]:
    """Index foreign keys and record the root identities observed by expansions."""
    by_table: dict[str, dict[tuple, dict[str, object]]] = {}
    observed: dict[str, set[tuple]] = {}
    for plan in plans:
        table = by_table.setdefault(plan.dependent["table"], {})
        parent_fields = {
            field["column"]: (name, field) for name, field in plan.principal["properties"].items()
        }
        url = (
            base + quote(plan.source_route, safe="") + "?" + urlencode({"$expand": plan.navigation})
        )
        source = plan.dependent if plan.source_role == "dependent" else plan.principal
        seen: set[tuple] = set()
        for row in page_rows(session, url, limit):
            source_key = identity(source, row, legacy=legacy)
            if source_key in seen:
                raise ValueError("Expanded entity-set pages repeated a root record.")
            seen.add(source_key)
            for target in plan.targets(session, url, row, limit):
                child, parent = (row, target) if plan.source_role == "dependent" else (target, row)
                key = identity(plan.dependent, child, legacy=legacy)
                values = table.setdefault(key, {})
                for child_column, parent_column in plan.columns:
                    name, field = parent_fields[parent_column]
                    if name not in parent or parent[name] is None:
                        raise ValueError("An expanded principal is missing a referenced key.")
                    value = encode_field(field, parent[name], legacy=legacy)
                    if values.setdefault(child_column, value) != value:
                        raise ValueError("Expanded navigations assign conflicting foreign keys.")
        if observed.setdefault(source["table"], seen) != seen:
            raise ValueError("Expanded queries returned different root records for the same table.")
    return by_table, observed


def insert_record(
    db: sqlite3.Connection, entity: dict, row: dict, references: dict[str, object], *, legacy: bool
) -> None:
    """Write scalar values and inferred foreign keys in one row insertion."""
    columns, values = [], []
    for name, field in entity["properties"].items():
        column = field["column"]
        if name in row:
            value = encode_field(field, row[name], legacy=legacy)
            if column in references and references[column] != value:
                raise ValueError(f"The navigation conflicts with structural property {name}.")
        elif column in references:
            value = references[column]
        else:
            raise ValueError(f"The service omitted structural property {name}.")
        columns.append(q(column))
        values.append(value)
    db.execute(
        f"INSERT INTO {q(entity['table'])} ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in values)})",
        values,
    )


def populate(capture: Path, out: Path, *, token: str, page_limit: int) -> int:
    """Compile and load a new database, publishing it only after integrity checks pass."""
    if out.exists() or out.is_symlink():
        raise ValueError("Choose a new SQLite output file.")
    if page_limit < 1:
        raise ValueError("The page limit must be positive.")
    out.parent.mkdir(parents=True, exist_ok=True)
    metadata = (capture / METADATA_FILE).read_bytes()
    uri, state = metadata_source(
        read_manifest(capture), hashlib.sha256(metadata).hexdigest(), len(metadata)
    )
    if not uri or state != "complete" or not uri.endswith("/$metadata") or urlsplit(uri).query:
        raise ValueError("Population requires a completed capture of a service metadata URL.")
    if token and urlsplit(uri).scheme != "https":
        raise ValueError("Use an HTTPS service when supplying a bearer token.")
    schema = inventory(metadata, metadata_uri=uri)
    legacy = b"http://schemas.microsoft.com/ado/" in metadata
    total = 0
    with tempfile.TemporaryDirectory(dir=out.parent) as work:
        staging = Path(work)
        report = compile_recipe(capture, staging / "recipe")
        sets = flat_records(report, schema["entity_sets"])
        plans = inferred_keys(report, sets)
        generated: dict[str, set[str]] = {}
        for plan in plans:
            columns = generated.setdefault(plan.dependent["table"], set())
            columns.update(child for child, _ in plan.columns)
        database = staging / "data.sqlite"
        with requests.Session() as session, closing(sqlite3.connect(database)) as db:
            session.trust_env = False
            session.headers["Accept"] = "application/json"
            if token:
                session.headers["Authorization"] = f"Bearer {token}"
            db.executescript((staging / "recipe/schema.sql").read_text(encoding="utf8"))
            for setting, value in report["required_pragmas"].items():
                db.execute(f"PRAGMA {setting} = {value}")
            with db:
                db.execute("BEGIN")
                db.execute("PRAGMA defer_foreign_keys = ON")
                base = uri.removesuffix("$metadata")
                inferred, observed = resolve_keys(session, base, plans, page_limit, legacy=legacy)
                for name, entity in sets:
                    table = entity["table"]
                    records = inferred.pop(table, {})
                    expected = observed.get(table)
                    empty = dict.fromkeys(generated.get(table, ()))
                    for row in page_rows(session, base + quote(name, safe=""), page_limit):
                        key = identity(entity, row, legacy=legacy)
                        if expected is not None:
                            if key not in expected:
                                raise ValueError(
                                    "Expanded and unexpanded queries disagree on root records."
                                )
                            expected.remove(key)
                        references = {**empty, **records.pop(key, {})}
                        insert_record(db, entity, row, references, legacy=legacy)
                        total += 1
                    if expected:
                        raise ValueError(
                            "Expanded and unexpanded queries disagree on root records."
                        )
                    if records:
                        raise ValueError(
                            "Expanded navigations reference missing dependent records."
                        )
                if inferred:
                    raise ValueError(
                        "Expanded navigations reference a table without a root entity set."
                    )
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("The service rows violate the generated foreign keys.")
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("The generated database failed its integrity check.")
        os.link(database, out)
    return total


def main(argv: Sequence[str] | None = None) -> None:
    """Populate a new SQLite database from a saved capture and its live service."""
    parser = argparse.ArgumentParser(prog="odatasql populate", description=main.__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-pages-per-set", type=int, default=1000)
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--prompt-token", action="store_true")
    auth.add_argument("--token-stdin", action="store_true")
    args = parser.parse_args(argv)
    token = ""
    if args.prompt_token or args.token_stdin:
        token = (getpass("Bearer token: ") if args.prompt_token else sys.stdin.readline()).strip()
        if not token:
            parser.error("The bearer token was empty.")
    try:
        rows = populate(args.capture, args.out, token=token, page_limit=args.max_pages_per_set)
    except requests.RequestException as exc:
        parser.exit(1, f"Population failed during an HTTP request ({type(exc).__name__}).\n")
    except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
        parser.exit(1, f"Population failed: {exc}\n")
    print(f"Rows loaded: {rows}\nDatabase: {args.out}")
