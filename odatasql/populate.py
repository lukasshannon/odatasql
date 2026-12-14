"""Load paged JSON entity sets into a new SQLite database using a verified capture."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests

from odatasql.capture.client import retry_after
from odatasql.capture.generic import inventory, service_root
from odatasql.capture.json_input import decode_capture_json
from odatasql.capture.manifest import CHOICE_FILE, METADATA_FILE, metadata_source, read_manifest
from odatasql.edm import PRIMITIVES, Binary, Spatial, Stream
from odatasql.engines.sqlite import SQLiteProfile
from odatasql.http import (
    MAX_RETRY_WAIT,
    RequestBudgetExceeded,
    RequestFailure,
    RequestOptions,
    add_request_arguments,
    join_service_url,
    preserve_request_settings,
    read_request_options,
)
from odatasql.population_progress import (
    ConsoleProgress,
    ProgressCallback,
    ProgressCallbackError,
    ProgressEvent,
    ProgressTracker,
)
from odatasql.population_reporting import PopulationMetrics
from odatasql.provenance.detection import sqlite_assessment
from odatasql.provenance.evidence import body_signals, header_signals, row_signals
from odatasql.sqlite.population_constraints import (
    ForeignKeyPositions,
    PopulationRowError,
    row_issue,
    skipped_set_summary,
    sqlite_issue,
)
from odatasql.sqlite.population_output import publish_population, repair_references
from odatasql.sqlite.population_resume import (
    PopulationCheckpoint,
    fingerprint,
    lease_path,
    merge_checkpoint_metrics,
    population_lease,
    resume_path,
)
from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.storage.columns import CANONICAL_KEY_TYPES, q

__all__ = [
    "populate",
    "page_rows",
    "flat_records",
    "inferred_keys",
    "resolve_keys",
    "identity",
    "insert_record",
    "encode_field",
    "ProgressEvent",
]


class PopulationHTTP:
    """Send bounded, paced requests across all entity-set and navigation pages."""

    def __init__(
        self,
        session: requests.Session,
        delay: float,
        max_requests: int | None,
        metrics: PopulationMetrics,
        progress: ProgressTracker | None,
    ) -> None:
        self.session = session
        self.delay = delay
        self.max_requests = max_requests
        self.requests = 0
        self.metrics = metrics
        self.progress = progress

    def get(
        self, url: str, *, timeout: tuple[int, int], allow_redirects: bool, stream: bool = False
    ) -> requests.Response:
        """Retry only rate-limited and unavailable responses, with sanitized errors."""
        wait = self.delay
        retry_status = None
        for attempt in range(3):
            if self.max_requests is not None and self.requests >= self.max_requests:
                raise RequestBudgetExceeded("Population request budget reached.")
            if wait:
                if retry_status is not None and self.progress is not None:
                    self.progress.emit("retry_wait", http_status=retry_status, wait_seconds=wait)
                started = time.perf_counter()
                try:
                    time.sleep(wait)
                except (OverflowError, OSError) as exc:
                    raise RequestBudgetExceeded(
                        "Population delay exceeds the platform sleep range."
                    ) from exc
                finally:
                    elapsed = time.perf_counter() - started
                    pacing = elapsed * (self.delay / wait)
                    self.metrics.add("pacing_seconds", pacing)
                    self.metrics.add("retry_wait_seconds", elapsed - pacing)
            self.requests += 1
            if self.progress is not None:
                self.progress.requests = self.requests
            started = time.perf_counter()
            try:
                response = self.session.get(
                    url, timeout=timeout, allow_redirects=allow_redirects, stream=stream
                )
            except requests.RequestException as exc:
                raise RequestFailure(f"HTTP request failed ({type(exc).__name__}).") from None
            finally:
                self.metrics.add("response_seconds", time.perf_counter() - started)
            self.metrics.signals.update(header_signals(response.headers))
            if not stream and response.status_code >= 400:
                self.metrics.signals.update(body_signals(response.content, error=True))
            self.metrics.record_error(response, url, self.session.headers)
            if response.status_code not in (429, 503) or attempt == 2:
                return response
            wait = max(
                self.delay,
                min(MAX_RETRY_WAIT, retry_after(response.headers.get("Retry-After")) or 2**attempt),
            )
            retry_status = response.status_code
            response.close()
        raise AssertionError("The retry loop always returns a response or raises.")


class InitialUnpagedFailure(RequestFailure):
    """The first request for a collection returned HTTP 500 before any rows were read."""


def query_url(url: str, options: dict[str, str]) -> str:
    """Encode query parameters once, preserving the original service path."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True)) | options
    return urlunsplit(parts._replace(query=urlencode(query)))


def offset_url(url: str, key: Sequence[str], size: int, offset: int) -> str:
    """Add missing entity keys as ordering tie-breakers for offset paging."""
    order = dict(parse_qsl(urlsplit(url).query)).get("$orderby", "")
    terms = [term.strip() for term in order.split(",")] if order else []
    if any(
        not re.fullmatch(r"(?:[^\W\d]\w*/)*[^\W\d]\w*(?:\s+(?:asc|desc))?", term) for term in terms
    ):
        raise ValueError("Offset paging requires $orderby to use property paths.")
    present = {term.split()[0] for term in terms}
    order = ",".join([*terms, *(name for name in key if name not in present)])
    return query_url(url, {"$top": str(size), "$skip": str(offset), "$orderby": order})


def query_options_for_sets(value: object) -> dict[str, dict[str, str]]:
    """Validate supported query options without echoing potentially sensitive values."""
    if not isinstance(value, dict):
        raise ValueError("Expected query options keyed by entity-set name.")
    for name, query in value.items():
        if not isinstance(name, str) or not name.isidentifier() or not isinstance(query, dict):
            raise ValueError("Expected a query-options object for each entity-set name.")
        for option, argument in query.items():
            if option not in {"$filter", "$select", "$orderby"}:
                raise ValueError("Only $filter, $select and $orderby are supported.")
            if not isinstance(argument, str) or not argument.strip():
                raise ValueError("Each query option must be a nonempty string.")
            if option == "$select" and any(
                item.strip() != "*" and not item.strip().isidentifier()
                for item in argument.split(",")
            ):
                raise ValueError("$select must list properties or * without nested options.")
    return value


def read_query_file(path: str) -> dict[str, dict[str, str]]:
    """Load a query-options file without echoing its contents in error messages."""
    try:
        value = decode_capture_json(Path(path).read_bytes(), "Query options")
    except (OSError, ValueError):
        raise argparse.ArgumentTypeError(
            "Could not read a valid query-options JSON file."
        ) from None
    try:
        return query_options_for_sets(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def page_rows(
    session: requests.Session | PopulationHTTP,
    url: str,
    limit: int,
    *,
    page_size: int | None = None,
    order_by: Sequence[str] = (),
    row_identity: Callable[[dict], tuple] | None = None,
    navigation: str | None = None,
) -> Iterator[dict]:
    """Read records using offset paging or opaque server continuations."""
    for _, _, row in positioned_rows(
        session,
        url,
        limit,
        page_size=page_size,
        order_by=order_by,
        row_identity=row_identity,
        navigation=navigation,
    ):
        yield row


def positioned_rows(
    session: requests.Session | PopulationHTTP,
    url: str,
    limit: int,
    *,
    page_size: int | None = None,
    order_by: Sequence[str] = (),
    row_identity: Callable[[dict], tuple] | None = None,
    navigation: str | None = None,
) -> Iterator[tuple[int, int, dict]]:
    """Retain the one-based page and row positions without exposing an entity's key."""
    if page_size is not None and (type(page_size) is not int or page_size < 1 or not order_by):
        raise ValueError("Offset paging requires a positive page size and an entity key.")
    base = url
    original = urlsplit(url)
    seen: set[str] = set()
    previous: frozenset[tuple] | None = None
    for index in range(limit):
        if page_size is not None:
            url = offset_url(base, order_by, page_size, index * page_size)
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
            if response.status_code == 401:
                raise RequestFailure("HTTP 401: token expired or refused.", status=401)
            if response.status_code != 200:
                error = (
                    InitialUnpagedFailure
                    if response.status_code == 500 and index == 0 and page_size is None
                    else RequestFailure
                )
                raise error(
                    f"Entity-set request returned HTTP {response.status_code}.",
                    status=response.status_code,
                )
            try:
                page = decode_capture_json(
                    response.content, "Entity-set response", exact_numbers=True
                )
            except ValueError:
                raise ValueError("Invalid entity-set JSON response.") from None
        if not isinstance(page, dict):
            raise ValueError("Expected an OData JSON entity-set response.")
        verbose = isinstance(page.get("d"), dict)
        if verbose:
            page = page["d"]
            rows = page.get("results")
            links = ["__next"] if "__next" in page else []
        else:
            rows = page.get("value")
            links = [
                key
                for key in ("@odata.nextLink", "@nextLink", "odata.nextLink", "__next")
                if key in page
            ]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Expected a collection of OData entity records.")
        if isinstance(session, PopulationHTTP):
            session.metrics.signals.add("json.verbose" if verbose else "json.light")
            session.metrics.signals.update(row_signals(rows[:32]))
        if links and (
            len(links) != 1 or not isinstance(page[links[0]], str) or not page[links[0]].strip()
        ):
            raise ValueError("Invalid OData collection continuation.")
        if page_size is not None:
            if not links and len(rows) > page_size:
                raise ValueError("The service returned more rows than the requested page size.")
            keys = frozenset(
                row_identity(row) if row_identity else tuple(str(row.get(key)) for key in order_by)
                for row in rows
            )
            if keys and keys == previous:
                raise ValueError("The service repeated an offset page and may have ignored $skip.")
            previous = keys
        if isinstance(session, PopulationHTTP) and session.progress is not None:
            session.progress.page_read(index + 1, len(rows), navigation=navigation)
        for row_number, row in enumerate(rows, start=1):
            yield index + 1, row_number, row
        if links:
            url = join_service_url(url, page[links[0]])
            page_size = None
        elif page_size is None or len(rows) < page_size:
            return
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


class CollectionPaging:
    """Apply paging options by entity-set name and record HTTP 500 fallbacks."""

    def __init__(
        self,
        default: int | None,
        overrides: Sequence[str],
        on_server_error: str,
        queries: dict[str, dict[str, str]],
    ) -> None:
        if default is not None and (type(default) is not int or default < 1):
            raise ValueError("Page size must be a positive integer.")
        if on_server_error not in ("fail", "retry-paged"):
            raise ValueError("Server error mode must be fail or retry-paged.")
        self.default = default
        self.retry = on_server_error == "retry-paged"
        self.queries = queries
        self.overrides: list[tuple[re.Pattern[str], int]] = []
        self.fallback_sets: set[str] = set()
        for rule in overrides:
            pattern, separator, size = rule.rpartition("=")
            try:
                if (
                    not separator
                    or not pattern
                    or not re.fullmatch(r"[0-9]+", size)
                    or int(size) < 1
                ):
                    raise ValueError
                self.overrides.append((re.compile(pattern), int(size)))
            except (ValueError, re.error):
                raise ValueError(
                    "Expected a valid REGEX=positive-integer page size override."
                ) from None

    def rows(
        self,
        session: requests.Session | PopulationHTTP,
        url: str,
        limit: int,
        name: str,
        entity: dict,
        *,
        legacy: bool,
    ) -> Iterator[tuple[int, int, dict]]:
        """Start a set read and retry once with a size of 100 after an initial HTTP 500."""
        size = next(
            (value for pattern, value in reversed(self.overrides) if pattern.search(name)),
            self.default,
        )
        if query := self.queries.get(name):
            url = query_url(url, query)

        def row_key(row: dict) -> tuple:
            try:
                return (True, *identity(entity, row, legacy=legacy))
            except (ValueError, TypeError, KeyError, OverflowError):
                return (False, *(repr(row.get(name)) for name in entity["key"]))

        try:
            yield from positioned_rows(
                session, url, limit, page_size=size, order_by=entity["key"], row_identity=row_key
            )
        except InitialUnpagedFailure:
            if not self.retry:
                raise
            self.fallback_sets.add(name)
            if isinstance(session, PopulationHTTP) and session.progress is not None:
                session.progress.emit("paging_fallback", http_status=500)
            yield from positioned_rows(
                session, url, limit, page_size=100, order_by=entity["key"], row_identity=row_key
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
    relationship: str | None = None

    def targets(
        self, session: requests.Session | PopulationHTTP, url: str, row: dict, limit: int
    ) -> Iterator[dict]:
        """Read expanded records, including a continuation scoped to this navigation."""
        if self.navigation not in row:
            raise ValueError(f"The service omitted expanded navigation {self.navigation}.")
        value = row[self.navigation]
        links = [
            row[self.navigation + suffix]
            for suffix in ("@odata.nextLink", "@nextLink", "odata.nextLink", "__next")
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
        continuation = join_service_url(url, links[0])
        source, target = urlsplit(url), urlsplit(continuation)
        route = re.escape(source.path) + r"\([^/]+\)/" + re.escape(self.navigation)
        if (source.scheme, source.netloc) != (target.scheme, target.netloc) or not re.fullmatch(
            route, target.path
        ):
            raise ValueError("The continuation points outside the expanded navigation route.")
        yield from page_rows(session, continuation, limit, navigation=self.navigation)


def inferred_keys(
    report: dict,
    sets: list[tuple[str, dict]],
    *,
    unresolved: list[dict] | None = None,
    excluded_routes: dict[str, list[str]] | None = None,
) -> list[InferredForeignKey]:
    """Select a usable expansion direction for each inferred foreign key."""
    routes = {entity["table"]: name for name, entity in sets}
    result = []
    for relation in report["relationships"]:
        principal_type, dependent_type = relation["principal"], relation["dependent"]
        principal = report["entities"][principal_type]
        dependent = report["entities"][dependent_type]
        if dependent["table"] not in routes:
            continue
        if relation["mapping"] != "inferred" and not relation.get("inferred_key_columns"):
            continue
        candidates = []
        excluded_sources: set[str] = set()
        for source, role in relation["navigation_sources"].items():
            owner = dependent_type if role == "dependent" else principal_type
            source_table = report["entities"][owner]["table"]
            source_route = routes.get(source_table)
            prefix = owner + "."
            navigation = source.removeprefix(prefix)
            if source_route and source.startswith(prefix) and navigation.isidentifier():
                candidates.append((role, source_route, navigation))
            elif not source_route and source.startswith(prefix) and navigation.isidentifier():
                excluded_sources.update((excluded_routes or {}).get(source_table, ()))
        columns = relation["sql_columns"]
        if relation["mapping"] != "inferred":
            generated = set(relation["inferred_key_columns"])
            columns = [(child, parent) for child, parent in columns if child in generated]
        if not candidates or principal["table"] not in routes:
            reason = "no selected root navigation can resolve the relationship"
            if unresolved is None:
                raise ValueError(f"{relation['id']}: {reason}.")
            detail = {
                "relationship": relation["id"],
                "table": dependent["table"],
                "columns": [child for child, _ in columns],
                "reason": reason,
            }
            blockers = excluded_sources if not candidates else set()
            if principal["table"] not in routes:
                blockers.update((excluded_routes or {}).get(principal["table"], ()))
            if blockers:
                unresolved.extend(
                    {**detail, "source_set": name, "cause": "excluded"} for name in sorted(blockers)
                )
            else:
                unresolved.append(detail)
            continue
        role, route, navigation = min(candidates)
        result.append(
            InferredForeignKey(
                dependent,
                principal,
                columns,
                route,
                navigation,
                role,
                relation["multiplicities"][0 if role == "dependent" else 1] == "*",
                relation["id"],
            )
        )
    return result


def expanded_keys(
    session: requests.Session | PopulationHTTP,
    base: str,
    plan: InferredForeignKey,
    limit: int,
    *,
    legacy: bool,
    paging: CollectionPaging | None = None,
) -> tuple[dict[tuple, dict[str, object]], str, set[tuple]]:
    """Resolve a single relationship independently of every other expansion."""
    rows: dict[tuple, dict[str, object]] = {}
    parent_fields = {
        field["column"]: (name, field) for name, field in plan.principal["properties"].items()
    }
    url = base + quote(plan.source_route, safe="") + "?" + urlencode({"$expand": plan.navigation})
    source = plan.dependent if plan.source_role == "dependent" else plan.principal
    seen: set[tuple] = set()
    source_rows = (
        (
            row
            for _, _, row in paging.rows(
                session, url, limit, plan.source_route, source, legacy=legacy
            )
        )
        if paging
        else page_rows(session, url, limit)
    )
    for row in source_rows:
        source_key = identity(source, row, legacy=legacy)
        if source_key in seen:
            raise ValueError("Expanded entity-set pages repeated a root record.")
        seen.add(source_key)
        for target in plan.targets(session, url, row, limit):
            child, parent = (row, target) if plan.source_role == "dependent" else (target, row)
            key = identity(plan.dependent, child, legacy=legacy)
            values = rows.setdefault(key, {})
            for child_column, parent_column in plan.columns:
                name, field = parent_fields[parent_column]
                if name not in parent or parent[name] is None:
                    raise ValueError("An expanded principal is missing a referenced key.")
                value = encode_field(field, parent[name], legacy=legacy)
                if values.setdefault(child_column, value) != value:
                    raise ValueError("Expanded navigations assign conflicting foreign keys.")
    return rows, source["table"], seen


def resolve_keys(
    session: requests.Session | PopulationHTTP,
    base: str,
    plans: list[InferredForeignKey],
    limit: int,
    *,
    legacy: bool,
    unresolved: list[dict] | None = None,
    paging: CollectionPaging | None = None,
    abort_on_error: bool = False,
) -> tuple[dict[str, dict[tuple, dict[str, object]]], dict[str, set[tuple]]]:
    """Index foreign keys and discard a failed expansion as a unit in skip mode."""
    by_table: dict[str, dict[tuple, dict[str, object]]] = {}
    observed: dict[str, set[tuple]] = {}
    progress = session.progress if isinstance(session, PopulationHTTP) else None
    for plan in plans:
        table_name = plan.dependent["table"]
        table = by_table.setdefault(table_name, {})
        try:
            measured = (
                session.metrics.measure_set(plan.source_route, "relationship")
                if isinstance(session, PopulationHTTP)
                else nullcontext()
            )
            scope = (
                progress.for_set(plan.source_route, plan.navigation) if progress else nullcontext()
            )
            with scope, measured:
                rows, source_table, seen = expanded_keys(
                    session, base, plan, limit, legacy=legacy, paging=paging
                )
            if source_table in observed and observed[source_table] != seen:
                raise ValueError("Expanded queries returned different root entities.")
            for key, values in rows.items():
                prior = table.get(key, {})
                if any(
                    column in prior and prior[column] != value for column, value in values.items()
                ):
                    raise ValueError("Expanded navigations assign conflicting foreign keys.")
        except (RequestFailure, ValueError, TypeError, KeyError) as exc:
            failure = report_failure(exc)
            if progress is not None:
                progress.emit(
                    "relationship_failed",
                    set_name=plan.source_route,
                    navigation=plan.navigation,
                    reason=failure["reason"],
                    http_status=failure.get("http_status"),
                )
            if unresolved is not None:
                unresolved.append(
                    {
                        "relationship": plan.relationship,
                        "source_set": plan.source_route,
                        "cause": "failed",
                        "navigation": plan.navigation,
                        "table": table_name,
                        "columns": [child for child, _ in plan.columns],
                        **failure,
                    }
                )
            if (
                unresolved is None
                or abort_on_error
                or isinstance(exc, RequestBudgetExceeded)
                or (isinstance(exc, RequestFailure) and exc.status == 401)
            ):
                raise
            continue
        observed[source_table] = seen
        for key, values in rows.items():
            table.setdefault(key, {}).update(values)
        if progress is not None:
            progress.emit(
                "relationship_finished", set_name=plan.source_route, navigation=plan.navigation
            )
    return by_table, observed


def link_failed_relationships(
    plans: list[InferredForeignKey],
    sets: list[tuple[str, dict]],
    skipped: list[dict],
    unresolved: list[dict],
) -> None:
    """Connect inferred relationships to root sets that failed to load."""
    routes = {entity["table"]: name for name, entity in sets}
    failures = {item["name"]: item for item in skipped if item["reason"] != "excluded"}
    known = {(item.get("relationship"), item.get("source_set")): item for item in unresolved}
    for plan in plans:
        for name in sorted({plan.source_route, routes[plan.principal["table"]]} & failures.keys()):
            failure = failures[name]
            detail = {
                "relationship": plan.relationship,
                "table": plan.dependent["table"],
                "columns": [child for child, _ in plan.columns],
                "source_set": name,
                "cause": "failed",
                "reason": failure["reason"],
            }
            if "http_status" in failure:
                detail["http_status"] = failure["http_status"]
            prior = known.get((plan.relationship, name))
            if prior is None:
                unresolved.append(detail)
            else:
                prior["set_failure"] = {
                    key: failure[key] for key in ("reason", "http_status") if key in failure
                }


def report_failure(exc: Exception) -> dict:
    """Produce an actionable error category without retaining untrusted messages."""
    if isinstance(exc, RequestFailure) and exc.status is not None:
        return {"reason": "HTTP request failed", "category": "http", "http_status": exc.status}
    if isinstance(exc, RequestFailure):
        return {"reason": "HTTP transport failed", "category": "http"}
    if isinstance(exc, PopulationRowError):
        category = "invalid_data" if exc.detail["constraint"] == "invalid_data" else "constraint"
        return {"reason": "Row rejected", "category": category}
    if isinstance(exc, sqlite3.IntegrityError):
        return {"reason": "SQLite row constraint failed", "category": "constraint"}
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return {
            "reason": "Invalid or inconsistent service data",
            "category": "invalid_data",
            "error_type": type(exc).__name__,
        }
    return {"reason": type(exc).__name__, "category": "other"}


def insert_record(
    db: sqlite3.Connection, entity: dict, row: dict, references: dict[str, object], *, legacy: bool
) -> None:
    """Write scalar values and inferred foreign keys in one row insertion."""
    write_record(db, entity["table"], encoded_record(entity, row, references, legacy=legacy))


def encoded_record(
    entity: dict, row: dict, references: dict[str, object], *, legacy: bool
) -> dict[str, object]:
    """Prepare the SQLite bindings for a record without publishing their values."""
    values = {}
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
        values[column] = value
    return values


def write_record(db: sqlite3.Connection, table: str, values: dict[str, object]) -> None:
    """Insert one record with bound values."""
    db.execute(
        f"INSERT INTO {q(table)} ({', '.join(map(q, values))}) "
        f"VALUES ({', '.join('?' for _ in values)})",
        tuple(values.values()),
    )


def load_set(
    db: sqlite3.Connection,
    http: PopulationHTTP,
    name: str,
    entity: dict,
    base: str,
    page_limit: int,
    *,
    legacy: bool,
    references: dict[tuple, dict[str, object]],
    expected: set[tuple] | None,
    generated: set[str],
    paging: CollectionPaging,
    positions: ForeignKeyPositions,
    row_errors: list[dict],
    skipped_rows: Counter[str],
    on_row_error: str,
    profile: SQLiteProfile | None = None,
) -> int:
    """Load a set atomically inside the outer transaction."""
    db.execute("SAVEPOINT population_set")
    try:
        count = 0
        empty = dict.fromkeys(generated)
        seen = set()
        url, table = base + quote(name, safe=""), entity["table"]
        for page, index, row in paging.rows(http, url, page_limit, name, entity, legacy=legacy):
            if http.metrics.observe_row:
                http.metrics.observe_row(name, row)
            values: dict[str, object] = {}
            try:
                key = identity(entity, row, legacy=legacy)
                seen.add(key)
                inferred = {**empty, **references.get(key, {})}
                values = encoded_record(entity, row, inferred, legacy=legacy)
                write_record(db, table, values)
                if profile:
                    profile.save_original(db, table, row, values)
            except sqlite3.IntegrityError as exc:
                kind, columns = sqlite_issue(exc, table, values)
            except (ValueError, KeyError, TypeError, OverflowError):
                columns = [
                    entity["properties"][field]["column"]
                    for field in entity["key"]
                    if field in row and row[field] is None
                ]
                kind = "not_null" if columns else "invalid_data"
            else:
                positions.record(table, key, page, index)
                count += 1
                continue
            detail = row_issue(table, page, index, kind, columns)
            row_errors.append(detail)
            if on_row_error == "skip-set":
                raise PopulationRowError(detail) from None
            skipped_rows[kind] += 1
        if expected is not None and seen != expected:
            raise ValueError("Expanded and unexpanded queries disagree on root records.")
        if references.keys() - seen:
            raise ValueError("Expanded navigations reference missing dependent records.")
    except BaseException:
        db.execute("ROLLBACK TO population_set")
        raise
    finally:
        db.execute("RELEASE population_set")
    return count


def finish_foreign_keys(
    db: sqlite3.Connection,
    positions: ForeignKeyPositions,
    loaded: list[dict],
    skipped: list[dict],
    row_errors: list[dict],
    skipped_rows: Counter[str],
    *,
    on_row_error: str,
    on_error: str,
    repair: bool,
    progress: ProgressTracker,
) -> dict:
    """Apply row policy to deferred violations without assuming a load order."""
    if repair:
        for violation in positions.violations():
            row_errors.extend({**item, "action": "repair"} for item in violation.issues)
        return repair_references(db)
    before: int | None = None

    def count_loaded_rows() -> int:
        return sum(
            db.execute(f"SELECT count(*) FROM main.{q(item['table'])}").fetchone()[0]
            for item in loaded
        )

    while violations := positions.violations():
        issues = [item for violation in violations for item in violation.issues]
        row_errors.extend(issues)
        names = {item["table"]: item["name"] for item in loaded}
        tables = {issue["table"] for issue in issues}
        if not tables <= names.keys():
            raise PopulationRowError(issues[0])
        if on_row_error == "skip-row":
            if before is None:
                before = count_loaded_rows()
            try:
                removed = sum(
                    db.execute(
                        f"DELETE FROM main.{q(violation.table)} AS child WHERE {violation.predicate}"
                    ).rowcount
                    for violation in violations
                )
            except sqlite3.IntegrityError:
                raise PopulationRowError(issues[0]) from None
            if not removed:
                raise PopulationRowError(issues[0])
            continue
        if on_error == "abort":
            raise PopulationRowError(issues[0])
        for table in sorted(tables):
            try:
                db.execute(f"DELETE FROM main.{q(table)}")
            except sqlite3.IntegrityError:
                raise PopulationRowError(issues[0]) from None
            skipped.append(
                {
                    "name": names[table],
                    "reason": "SQLite row constraint failed",
                    "category": "constraint",
                }
            )
            progress.emit(
                "set_skipped", set_name=names[table], reason="Deferred foreign-key constraint"
            )
        loaded[:] = [item for item in loaded if item["table"] not in tables]
    if before is not None:
        skipped_rows["foreign_key"] += before - count_loaded_rows()
    return {}


def save_failed_row_report(staging: Path, out: Path, report: dict) -> None:
    """Publish failed-run diagnostics separately from any existing snapshot report."""
    temporary = staging / "failed.report.json"
    temporary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, out.with_name(out.name + ".failed.report.json"))


def population_source(capture: Path, service_url: str | None) -> tuple[str, dict]:
    """Read the inventory and service URL from a complete capture or standalone EDMX."""
    if service_url is None:
        metadata = (capture / METADATA_FILE).read_bytes()
        uri, state = metadata_source(
            read_manifest(capture), hashlib.sha256(metadata).hexdigest(), len(metadata)
        )
        if not uri or state != "complete" or not uri.endswith("/$metadata") or urlsplit(uri).query:
            raise ValueError("Population requires a completed capture of a service metadata URL.")
    else:
        if not capture.is_file():
            raise ValueError("--service-url with population requires a local metadata file.")
        metadata = capture.read_bytes()
        try:
            uri = service_root(service_url) + "/$metadata"
        except argparse.ArgumentTypeError as exc:
            raise ValueError(str(exc)) from None
    return uri, inventory(metadata, metadata_uri=uri)


def select_sets(
    schema: dict, include: Sequence[str], exclude: Sequence[str], queries: dict[str, dict[str, str]]
) -> tuple[list[dict], list[dict]]:
    """Apply inclusion and exclusion to discovered sets and reject unknown query targets."""
    if queries.keys() - {item["name"] for item in schema["entity_sets"]}:
        raise ValueError("Query options target an unknown entity set.")
    try:
        includes = [re.compile(pattern) for pattern in include]
        excludes = [re.compile(pattern) for pattern in exclude]
    except re.error:
        raise ValueError("Invalid entity-set selection regex.") from None
    selected, skipped = [], []
    for item in schema["entity_sets"]:
        name = item["name"]
        if (includes and not any(p.search(name) for p in includes)) or any(
            p.search(name) for p in excludes
        ):
            skipped.append({"name": name, "reason": "excluded"})
        else:
            selected.append(item)
    return selected, skipped


def validate_transport(uri: str, options: RequestOptions, delay: float, budget: int | None) -> None:
    """Check pacing and credential requirements before making service requests."""
    if budget is not None and budget < 1:
        raise ValueError("The request limit must be positive.")
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("The request delay must be a finite nonnegative number.")
    if (
        options.token or any(name.lower() == "authorization" for name in options.headers)
    ) and urlsplit(uri).scheme != "https":
        raise ValueError("Use an HTTPS service when supplying a bearer token.")


@contextmanager
def open_transport(
    options: RequestOptions,
    delay: float,
    budget: int | None,
    *,
    metrics: PopulationMetrics,
    progress: ProgressTracker | None = None,
    session: requests.Session | None = None,
    session_factory: Callable[[], requests.Session] | None = None,
    configure: bool = True,
) -> Iterator[PopulationHTTP]:
    """Share the paced authenticated transport between probe and load operations."""
    context = (
        preserve_request_settings(session)
        if session is not None
        else (session_factory or requests.Session)()
    )
    with context as active:
        if configure or session is None and session_factory is None:
            options.configure(active)
        elif options.token:
            RequestOptions(options.token, trust_env=active.trust_env).configure(active)
        if active.headers.get("Accept") in (None, "*/*"):
            active.headers["Accept"] = "application/json"
        yield PopulationHTTP(active, delay, budget, metrics, progress)


def probe_sets(
    capture: Path,
    *,
    request_options: RequestOptions,
    service_url: str | None = None,
    delay: float = 0,
    max_requests: int | None = None,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    query_options: dict[str, dict[str, str]] | None = None,
    report_service_errors: bool = False,
) -> dict:
    """Check selected root collection routes with $top=1 and return only HTTP evidence."""
    started = time.perf_counter()
    metrics = PopulationMetrics(request_options, report_service_errors)
    uri, schema = population_source(capture, service_url)
    validate_transport(uri, request_options, delay, max_requests)
    queries = query_options_for_sets({} if query_options is None else query_options)
    selected, skipped = select_sets(schema, include, exclude, queries)
    base = uri.removesuffix("$metadata")
    probes = [{"name": item["name"], "state": "pending"} for item in selected]
    stop_reason = None
    with open_transport(request_options, delay, max_requests, metrics=metrics) as http:
        for item, result in zip(selected, probes, strict=True):
            name = item["name"]
            if not item["root_collection"] or not name.isidentifier():
                result.update(state="skipped", reason="no_unambiguous_root_route")
                continue
            url = query_url(base + quote(name, safe=""), queries.get(name, {}) | {"$top": "1"})
            start = http.requests
            try:
                with (
                    metrics.measure_set(name, "probe"),
                    http.get(url, timeout=(15, 60), allow_redirects=False, stream=True) as response,
                ):
                    status = response.status_code
                    result.update(state="checked", http_status=status)
                    if status == 401:
                        stop_reason = "token_expired_or_refused"
            except RequestBudgetExceeded:
                stop_reason = "request_budget_exhausted"
                result.update(state="interrupted", reason=stop_reason)
            except RequestFailure:
                result.update(state="request_failed")
            result["request_count"] = http.requests - start
            if stop_reason:
                break
    return {
        "service_url": request_options.redact(base),
        "probes": probes,
        "skipped_sets": skipped,
        "request_count": http.requests,
        "stop_reason": stop_reason,
        **metrics.report(started),
    }


def populate(
    capture: Path,
    out: Path,
    *,
    token: str = "",
    page_limit: int = 1000,
    page_size: int | None = None,
    page_size_for: Sequence[str] = (),
    on_server_error: str = "fail",
    query_options: dict[str, dict[str, str]] | None = None,
    request_options: RequestOptions | None = None,
    delay: float = 0,
    max_requests: int | None = None,
    on_error: str = "abort",
    on_row_error: str = "skip-set",
    report_service_errors: bool = False,
    progress: ProgressCallback | None = None,
    observe_row: Callable[[str, dict], None] | None = None,
    _profile: SQLiteProfile | None = None,
    references_from_files: Sequence[Sequence[str]] = (),
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    repair_missing_references: bool = False,
    replace: bool = False,
    resume: bool = False,
    session: requests.Session | None = None,
    session_factory: Callable[[], requests.Session] | None = None,
    service_url: str | None = None,
) -> int:
    """Compile and populate a SQLite snapshot, returning the final loaded row count.

    Supply either a complete capture or a local EDMX file and service URL. The
    caller owns a supplied session. Sessions returned by the factory are closed.
    """
    clock_start = time.perf_counter()
    tracker = ProgressTracker(progress, clock_start)
    tracker.begin_phase("prepare")
    started = datetime.now(timezone.utc).isoformat()
    if out.is_symlink() or out.exists() and (not replace or not out.is_file()):
        raise ValueError("Choose a new SQLite output file or use --replace.")
    if capture.is_dir():
        inputs = [
            capture / name
            for name in (METADATA_FILE, CHOICE_FILE, "manifest.json", "raw/relationships.json")
        ]
    else:
        inputs = [capture, capture.with_name("relationships.json")]
    destinations = [
        out,
        *(
            out.with_name(out.name + suffix)
            for suffix in (".previous", ".report.json", ".failed.report.json", ".lock")
        ),
    ]
    if resume:
        destinations.extend((resume_path(out), lease_path(out)))
    if {file.resolve() for file in destinations} & {file.resolve() for file in inputs}:
        raise ValueError("The database path would replace a population input.")
    if page_limit < 1:
        raise ValueError("The page limit must be positive.")
    if on_error not in ("abort", "skip"):
        raise ValueError("The population error mode must be abort or skip.")
    if on_row_error not in ("skip-set", "skip-row"):
        raise ValueError("The row error mode must be skip-set or skip-row.")
    queries = query_options_for_sets({} if query_options is None else query_options)
    paging = CollectionPaging(page_size, page_size_for, on_server_error, queries)
    if token and request_options is not None:
        raise ValueError("Supply credentials through token or request_options.")
    uri, schema = population_source(capture, service_url)
    options = request_options or RequestOptions(
        token, trust_env=session.trust_env if session else False
    )
    validate_transport(uri, options, delay, max_requests)
    metrics = PopulationMetrics(options, report_service_errors)
    metrics.observe_row = observe_row
    selected, skipped = select_sets(schema, include, exclude, queries)
    legacy = any(
        (item.get("namespace") or "").startswith("http://schemas.microsoft.com/ado/")
        for item in schema["schemas"]
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    unresolved: list[dict] = []
    loaded: list[dict] = []
    row_errors: list[dict] = []
    skipped_rows: Counter[str] = Counter()
    report: dict = {
        "started_at": started,
        "service_url": options.redact(uri.removesuffix("$metadata")),
        "row_errors": row_errors,
        "skipped_rows_by_constraint": skipped_rows,
    }
    with tempfile.TemporaryDirectory(dir=out.parent) as work, ExitStack() as resume_scope:
        staging = Path(work)
        recipe = compile_recipe(
            capture,
            staging / "recipe",
            metadata_uri=uri,
            references_from_files=references_from_files,
        )
        sets = flat_records(recipe, selected)
        fallback = unresolved if on_error == "skip" or include or exclude else None
        excluded = {entry["name"] for entry in skipped}
        excluded_routes: dict[str, list[str]] = {}
        for entry in schema["entity_sets"]:
            if entry["name"] in excluded and (
                entity := recipe["entities"].get(entry["entity_type"])
            ):
                excluded_routes.setdefault(entity["table"], []).append(entry["name"])
        plans = inferred_keys(recipe, sets, unresolved=fallback, excluded_routes=excluded_routes)
        generated: dict[str, set[str]] = {}
        for plan in plans:
            generated.setdefault(plan.dependent["table"], set()).update(
                child for child, _ in plan.columns
            )
        database = staging / "data.sqlite"
        stage_database = database
        signature = None
        if resume:
            resume_scope.enter_context(population_lease(out))
            stage_database = resume_path(out)
            if (
                stage_database.is_symlink()
                or stage_database.exists()
                and not stage_database.is_file()
            ):
                raise ValueError("The resume checkpoint must be a regular file.")
            signature = fingerprint(
                {
                    "format": 1,
                    "uri": uri,
                    "inputs": recipe["input_sha256"],
                    "sql": recipe["schema_sql_sha256"],
                    "sets": [name for name, _ in sets],
                    "include": list(include),
                    "exclude": list(exclude),
                    "queries": queries,
                    "page_size": page_size,
                    "page_size_for": list(page_size_for),
                    "on_server_error": on_server_error,
                    "on_error": on_error,
                    "on_row_error": on_row_error,
                    "repair_references": repair_missing_references,
                    "report_service_errors": report_service_errors,
                    "headers": {
                        name.lower(): value
                        for name, value in options.values().items()
                        if name.lower() not in ("authorization", "proxy-authorization", "cookie")
                    },
                }
            )
        transport = open_transport(
            options,
            delay,
            max_requests,
            metrics=metrics,
            progress=tracker,
            session=session,
            session_factory=session_factory,
            configure=request_options is not None,
        )
        with transport as http, closing(sqlite3.connect(stage_database)) as db:
            sql = (staging / "recipe/schema.sql").read_text(encoding="utf8")
            checkpoint = PopulationCheckpoint(db, signature, sql) if signature is not None else None
            if checkpoint is None:
                db.executescript(sql)
                if _profile:
                    for table in _profile.spellings:
                        db.execute(_profile.original_ddl(table, staging=True))
            for setting, value in recipe["required_pragmas"].items():
                db.execute(
                    f"PRAGMA {setting} = {0 if checkpoint and setting == 'foreign_keys' else value}"
                )
            positions = ForeignKeyPositions(db, sets, durable=resume)
            prior = (checkpoint.read("load") or {}) if checkpoint else {}
            prior_requests = prior.get("request_count", 0)
            prior_metrics = prior.get("metrics", {})
            completed = set(prior.get("completed", ()))
            if prior:
                report["started_at"] = prior["started_at"]
                loaded.extend(prior["loaded"])
                skipped[:] = prior["skipped"]
                row_errors.extend(prior["row_errors"])
                skipped_rows.update(prior["skipped_rows"])
                paging.fallback_sets.update(prior["paging_fallback_sets"])
            if checkpoint:
                report["resumed_sets"] = sorted(completed)
            saved_relationships = checkpoint.read_relationships() if checkpoint else None
            tracker.plan(
                tuple(name for name, _ in sets if name not in completed),
                (
                    tuple(f"{plan.source_route}.{plan.navigation}" for plan in plans)
                    if saved_relationships is None
                    else ()
                ),
                delay,
            )

            def measurements() -> dict:
                return merge_checkpoint_metrics(prior_metrics, metrics.report(clock_start))

            def commit_checkpoint() -> None:
                if checkpoint is not None:
                    checkpoint.write(
                        "load",
                        {
                            "started_at": report["started_at"],
                            "completed": sorted(completed),
                            "loaded": loaded,
                            "skipped": skipped,
                            "row_errors": row_errors,
                            "skipped_rows": skipped_rows,
                            "paging_fallback_sets": sorted(paging.fallback_sets),
                            "request_count": prior_requests + http.requests,
                            "metrics": measurements(),
                        },
                    )
                    db.commit()

            def failed_report() -> None:
                link_failed_relationships(plans, sets, skipped, unresolved)
                save_failed_row_report(
                    staging,
                    out,
                    {
                        **report,
                        "status": "failed",
                        "request_count": prior_requests + http.requests,
                        "skipped_sets": skipped,
                        "skipped_set_summary": skipped_set_summary(skipped),
                        "unresolved_relationships": unresolved,
                        **measurements(),
                    },
                )

            with db:
                db.execute("BEGIN")
                db.execute("PRAGMA defer_foreign_keys = ON")
                base = uri.removesuffix("$metadata")
                if plans and saved_relationships is None:
                    tracker.begin_phase("relationships")
                try:
                    if saved_relationships is None:
                        inferred, observed = resolve_keys(
                            http,
                            base,
                            plans,
                            page_limit,
                            legacy=legacy,
                            unresolved=unresolved,
                            paging=paging,
                            abort_on_error=fallback is None,
                        )
                        if checkpoint:
                            checkpoint.write_relationships(inferred, observed, unresolved)
                            commit_checkpoint()
                    else:
                        inferred, observed, previous_unresolved = saved_relationships
                        unresolved[:] = previous_unresolved
                        db.commit()
                except RequestFailure:
                    if report_service_errors:
                        failed_report()
                    raise
                for item in unresolved:
                    generated.setdefault(item["table"], set()).update(item["columns"])
                tracker.begin_phase("load")
                for item in skipped:
                    if item["reason"] == "excluded":
                        tracker.emit("set_skipped", set_name=item["name"], reason=item["reason"])
                for name, entity in sets:
                    if name in completed:
                        continue
                    if checkpoint:
                        db.execute("BEGIN")
                    table = entity["table"]
                    try:
                        with tracker.for_set(name), metrics.measure_set(name, "load"):
                            count = load_set(
                                db,
                                http,
                                name,
                                entity,
                                base,
                                page_limit,
                                legacy=legacy,
                                references=inferred.get(table, {}),
                                expected=observed.get(table),
                                generated=generated.get(table, set()),
                                paging=paging,
                                positions=positions,
                                row_errors=row_errors,
                                skipped_rows=skipped_rows,
                                on_row_error=on_row_error,
                                profile=_profile,
                            )
                    except (RequestFailure, sqlite3.Error, ValueError, TypeError) as exc:
                        failure = report_failure(exc)
                        if (
                            on_error != "skip"
                            or isinstance(exc, RequestBudgetExceeded)
                            or (isinstance(exc, RequestFailure) and exc.status == 401)
                        ):
                            tracker.emit(
                                "set_failed",
                                set_name=name,
                                reason=failure["reason"],
                                http_status=failure.get("http_status"),
                            )
                            if (
                                row_errors
                                or report_service_errors
                                and isinstance(exc, RequestFailure)
                            ):
                                skipped.append({"name": name, **failure})
                                failed_report()
                            raise
                        skipped.append({"name": name, **failure})
                        if checkpoint:
                            completed.add(name)
                            commit_checkpoint()
                        tracker.emit(
                            "set_skipped",
                            set_name=name,
                            reason=failure["reason"],
                            http_status=failure.get("http_status"),
                        )
                        continue
                    loaded.append({"name": name, "table": table, "rows": count})
                    if checkpoint:
                        completed.add(name)
                        commit_checkpoint()
                    tracker.emit("set_loaded", set_name=name, row_count=count)
                tracker.begin_phase("checks")
                result_scope = closing(sqlite3.connect(database)) if checkpoint else nullcontext(db)
                with result_scope as result_db, result_db:
                    if checkpoint:
                        db.backup(result_db)
                        for setting, value in recipe["required_pragmas"].items():
                            result_db.execute(f"PRAGMA {setting} = {value}")
                        positions = ForeignKeyPositions(result_db, sets, durable=True)
                        result_db.execute("BEGIN")
                        result_db.execute("PRAGMA defer_foreign_keys = ON")
                    try:
                        repairs = finish_foreign_keys(
                            result_db,
                            positions,
                            loaded,
                            skipped,
                            row_errors,
                            skipped_rows,
                            on_row_error=on_row_error,
                            on_error=on_error,
                            repair=repair_missing_references,
                            progress=tracker,
                        )
                    except PopulationRowError:
                        failed_report()
                        raise
                    if checkpoint:
                        positions.remove_positions()
                        checkpoint.remove_state(result_db)
                    if result_db.execute("PRAGMA foreign_key_check").fetchone():
                        raise ValueError("The service rows violate the generated foreign keys.")
                    if result_db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise ValueError("The generated database failed its integrity check.")
                    for item in loaded:
                        item["rows"] = result_db.execute(
                            f"SELECT count(*) FROM {q(item['table'])}"
                        ).fetchone()[0]
                    if checkpoint:
                        result_db.commit()
                        # Rebuild the file so dropped checkpoint contents cannot survive in free pages.
                        result_db.execute("VACUUM")
            link_failed_relationships(plans, sets, skipped, unresolved)
            report.update(
                loaded_sets=loaded,
                skipped_sets=skipped,
                skipped_set_summary=skipped_set_summary(skipped),
                repairs=repairs,
                unresolved_relationships=unresolved,
                request_count=prior_requests + http.requests,
                paging_fallback_sets=sorted(paging.fallback_sets),
                **measurements(),
            )
        captured_signals = [
            item["rule"]
            for item in recipe["provenance"]["evidence"]
            if item["location"] == "capture"
        ]
        report["provenance"] = sqlite_assessment(
            recipe["source"],
            capture=captured_signals,
            population=report["signals"],
        )
        tracker.begin_phase("publish")
        publish_population(database, out, report, replace=replace)
        if resume:
            stage_database.unlink()
    return sum(item["rows"] for item in loaded)


def add_population_arguments(parser: argparse.ArgumentParser, *, allow_probe: bool = False) -> None:
    """Register population switches shared by populate and fetch."""
    parser.add_argument(
        "--out",
        type=Path,
        required=not allow_probe,
        help=(
            "SQLite output path, or an optional JSON report path with --probe"
            if allow_probe
            else "SQLite output path"
        ),
    )
    if allow_probe:
        parser.add_argument(
            "--probe",
            action="store_true",
            help="check selected sets with $top=1 and emit an HTTP report",
        )
    parser.add_argument(
        "--query-options",
        type=read_query_file,
        metavar="FILE",
        help="JSON mapping of entity-set names to query options",
    )
    parser.add_argument("--max-pages-per-set", type=int, default=1000)
    parser.add_argument("--page-size", type=int, metavar="N", help="read ordered offset pages")
    parser.add_argument(
        "--page-size-for",
        action="append",
        default=[],
        metavar="REGEX=N",
        help="override page size for matching sets (repeatable)",
    )
    parser.add_argument(
        "--on-server-error",
        choices=("fail", "retry-paged"),
        default="fail",
        help="retry an initial unpaged HTTP 500 with a page size of 100",
    )
    parser.add_argument("--delay", type=float, default=0)
    parser.add_argument("--max-requests", type=int)
    parser.add_argument("--on-error", choices=("abort", "skip"), default="abort")
    parser.add_argument(
        "--report-service-errors",
        action="store_true",
        help="include sanitized OData error codes and first message lines",
    )
    parser.add_argument(
        "--on-row-error",
        choices=("skip-set", "skip-row"),
        default="skip-set",
        help="roll back the set or retain its other valid rows",
    )
    parser.add_argument("--include", action="append", default=[], metavar="REGEX")
    parser.add_argument("--exclude", action="append", default=[], metavar="REGEX")
    parser.add_argument("--repair-references", action="store_true")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="checkpoint completed sets and continue a matching interrupted load",
    )


def run_population(
    parser: argparse.ArgumentParser,
    source: Path,
    args: argparse.Namespace,
    options: RequestOptions,
    *,
    service_url: str | None = None,
) -> None:
    """Run the shared population CLI and summarize the report."""
    renderer = ConsoleProgress(sys.stderr)
    recovery = ""
    try:
        rows = populate(
            source,
            args.out,
            page_limit=args.max_pages_per_set,
            page_size=args.page_size,
            page_size_for=args.page_size_for,
            on_server_error=args.on_server_error,
            query_options=args.query_options,
            request_options=options,
            delay=args.delay,
            max_requests=args.max_requests,
            on_error=args.on_error,
            on_row_error=args.on_row_error,
            report_service_errors=args.report_service_errors,
            progress=renderer,
            include=args.include,
            exclude=args.exclude,
            repair_missing_references=args.repair_references,
            replace=args.replace,
            resume=args.resume,
            service_url=service_url,
        )
    except KeyboardInterrupt:
        renderer.finish()
        if args.resume and resume_path(args.out).is_file():
            recovery = " Rerun with --resume to continue."
        parser.exit(130, f"Population interrupted.{recovery}\n")
    except requests.RequestException as exc:
        renderer.finish()
        parser.exit(1, f"Population failed during an HTTP request ({type(exc).__name__}).\n")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, ProgressCallbackError) as exc:
        renderer.finish()
        if args.resume and isinstance(exc, RequestFailure) and resume_path(args.out).is_file():
            recovery = " Rerun with --resume to continue."
        parser.exit(1, f"Population failed: {options.redact(str(exc))}{recovery}\n")
    finally:
        renderer.finish()
    report_path = args.out.with_name(args.out.name + ".report.json")
    report = json.loads(report_path.read_bytes())
    print(f"Rows loaded: {rows}\nDatabase: {args.out}\nReport: {report_path}")
    for cause, count in sorted(report["skipped_set_summary"]["by_cause"].items()):
        print(f"Skipped sets ({cause.replace('_', ' ')}): {count}")
    for status, count in sorted(report["skipped_set_summary"]["by_http_status"].items()):
        print(f"Skipped sets (HTTP {status}): {count}")
    for table, changes in report["repairs"].items():
        print(
            f"{table}: {changes['cleared']} references cleared, {changes['dropped']} rows dropped"
        )


def run_probe(
    parser: argparse.ArgumentParser, source: Path, args: argparse.Namespace, options: RequestOptions
) -> None:
    """Print the HTTP report and optionally write it to a new file."""
    try:
        if args.out is not None and (args.out.exists() or args.out.is_symlink()):
            raise ValueError("Choose a new probe report path.")
        report = probe_sets(
            source,
            request_options=options,
            service_url=args.service_url,
            delay=args.delay,
            max_requests=args.max_requests,
            include=args.include,
            exclude=args.exclude,
            query_options=args.query_options,
            report_service_errors=args.report_service_errors,
        )
        body = json.dumps(report, indent=2) + "\n"
        if args.out is not None:
            with args.out.open("x", encoding="utf-8") as stream:
                stream.write(body)
        print(body, end="")
    except requests.RequestException as exc:
        parser.exit(1, f"Probe failed during an HTTP request ({type(exc).__name__}).\n")
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Probe failed: {options.redact(str(exc))}\n")
    if report["stop_reason"] == "token_expired_or_refused":
        parser.exit(1, "HTTP 401: token expired or refused.\n")
    if report["stop_reason"] == "request_budget_exhausted":
        parser.exit(1, "Probe request budget reached.\n")


def main(argv: Sequence[str] | None = None) -> None:
    """Populate a new SQLite database from saved metadata and its live service."""
    parser = argparse.ArgumentParser(prog="odatasql populate", description=main.__doc__)
    parser.add_argument("capture", type=Path, nargs="?")
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--service-url")
    add_population_arguments(parser, allow_probe=True)
    add_request_arguments(parser)
    args = parser.parse_args(argv)
    if args.capture is not None:
        if args.metadata is not None or args.service_url is not None:
            parser.error("Use either a capture directory or --metadata FILE --service-url URL.")
        source = args.capture
    elif args.metadata is not None and args.service_url is not None:
        source = args.metadata
    else:
        parser.error("Supply a capture directory or --metadata FILE --service-url URL.")
    if not args.probe and args.out is None:
        parser.error("--out is required when populating a database.")
    if args.probe and args.resume:
        parser.error("--resume requires a database load.")
    try:
        options = read_request_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.probe:
        run_probe(parser, source, args, options)
    else:
        run_population(parser, source, args, options, service_url=args.service_url)
