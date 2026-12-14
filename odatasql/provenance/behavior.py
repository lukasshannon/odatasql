"""Bounded read-only OData experiments and local replay of fixed comparisons."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote

from odatasql.capture.json_input import decode_capture_json
from odatasql.http import RequestBudgetExceeded, RequestFailure, RequestOptions
from odatasql.populate import (
    PopulationHTTP,
    open_transport,
    population_source,
    query_url,
    validate_transport,
)
from odatasql.population_reporting import PopulationMetrics

# Each entry pairs a constant OData predicate with its SQL Server and SQLite equivalents.
# Never execute query text from an artifact or a response.
TESTS = {
    "case": ("'a' eq 'A'", "N'a' = N'A'", "'a' = 'A'"),
    "accent": ("'e' eq 'é'", "N'e' = N'é'", "'e' = 'é'"),
    "trailing_space": ("'x' eq 'x '", "N'x' = N'x '", "'x' = 'x '"),
    "mixed_case_order": ("'Z' lt 'a'", "N'Z' < N'a'", "'Z' < 'a'"),
    "decimal": (
        "1.0000000000000001 gt 1.0",
        "1.0000000000000001 > 1.0",
        "1.0000000000000001 > 1.0",
    ),
    "timestamp": (
        "2020-01-01T00:00:00.0000001Z gt 2020-01-01T00:00:00Z",
        "CAST('2020-01-01T00:00:00.0000001Z' AS datetimeoffset(7)) > CAST('2020-01-01T00:00:00Z' AS datetimeoffset(7))",
        None,
    ),
}
LIMIT = (
    "Service observations do not establish the underlying engine or individual column collations."
)


def sample_format(kind: str, value: object) -> dict:
    """Keep wire shape and precision only, never actual digits or timestamp text."""
    if kind == "Edm.Decimal" and isinstance(value, (str, Decimal, int)):
        try:
            decimal = Decimal(str(value))
        except InvalidOperation:
            return {}
        if decimal.is_finite():
            parts = decimal.as_tuple()
            exponent = int(parts.exponent)
            return {
                "encoding": "string" if isinstance(value, str) else "number",
                "digits": len(parts.digits) + max(0, exponent),
                "scale": max(0, -exponent),
            }
    if isinstance(value, str) and kind in {"Edm.DateTimeOffset", "Edm.DateTime", "Edm.TimeOfDay"}:
        if value.startswith("/Date("):
            return {"encoding": "legacy"}
        match = re.fullmatch(
            r"(?:\d{4}-\d\d-\d\dT)?\d\d:\d\d:\d\d(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?", value
        )
        if match:
            zone = match[2]
            return {
                "encoding": "utc" if zone == "Z" else "offset" if zone else "local",
                "fractional_digits": len(match[1] or ""),
            }
    return {}


class ProbeClient:
    """Track a shared stop condition and attempt ledger for one experiment."""

    def __init__(
        self, http: PopulationHTTP, root: str, limit: int, name: str, entries: list[dict]
    ) -> None:
        self.http = http
        self.root = root
        self.limit = limit
        self.name = name
        self.entries = entries
        self.stopped = ""

    def ask(
        self, code: str, category: str, description: str, query: dict, skip: str = ""
    ) -> list | None:
        """Issue a single logical request, recording retries and sanitized outcomes."""
        item = {
            "id": code,
            "category": category,
            "description": description,
            "set": self.name,
            "property": query["$select"],
            "executed": False,
            "requests": 0,
            "outcome": "unknown",
        }
        self.entries.append(item)
        if skip or self.stopped or self.http.requests >= self.limit:
            item["reason"] = skip or self.stopped or "budget exhausted"
            return None
        before = self.http.requests
        item["executed"] = True
        try:
            url = query_url(self.root, {"$top": "1", **query})
            with self.http.get(url, timeout=(15, 60), allow_redirects=False) as response:
                status = response.status_code
                item["http_status"] = status
                if status in (401, 429, 503):
                    self.stopped = "authentication or backoff limit"
                if category == "error":
                    item["outcome"] = "rejected" if status in (400, 422) else "unknown"
                    return None
                if status != 200:
                    item["reason"] = "HTTP failure"
                    return None
                body: Any = decode_capture_json(response.content, "probe", exact_numbers=True)
                page = body.get("d", body)
                rows = page.get("results" if "d" in body else "value")
                if any(
                    k in page for k in ("@odata.nextLink", "@nextLink", "odata.nextLink", "__next")
                ):
                    item["reason"] = "incomplete or ignored row limit"
                    return None
                if (
                    not isinstance(rows, list)
                    or len(rows) > 1
                    or (rows and not isinstance(rows[0], dict))
                ):
                    raise ValueError
                if not rows and category == "ordering":
                    item["reason"] = "no sort endpoint"
                    return None
                item["outcome"] = "nonempty" if rows else "empty"
                return rows
        except RequestBudgetExceeded:
            self.stopped = "budget exhausted during retry"
            item["reason"] = self.stopped
        except (RequestFailure, ValueError, ArithmeticError, TypeError, AttributeError):
            item["reason"] = "transport or invalid response"
        finally:
            item["requests"] = self.http.requests - before
        return None


class Experiment:
    """Select one representative root set, preferring observable nullable text and facets."""

    def __init__(self, report: dict) -> None:
        candidates = []
        for container in report["entity_containers"].values():
            for name, resource in container["resources"].items():
                if resource["kind"] != "EntitySet" or not name.isidentifier():
                    continue
                entity = report["entities"][resource["entity_type"]]
                fields = {k: v for k, v in entity["properties"].items() if k.isidentifier()}
                if not fields:
                    continue
                formats: dict[str, str] = {}
                nullable = ""
                for field, spec in sorted(fields.items()):
                    kind = spec.get("storage", {}).get("primitive", spec["type"])
                    if kind in (
                        "Edm.Decimal",
                        "Edm.DateTimeOffset",
                        "Edm.DateTime",
                        "Edm.TimeOfDay",
                    ):
                        formats.setdefault(kind, field)
                    if kind == "Edm.String" and not spec["required"] and not nullable:
                        nullable = field
                candidates.append(
                    (
                        bool(nullable),
                        len(formats),
                        name,
                        nullable,
                        formats,
                        next((k for k in entity["key"] if k in fields), min(fields)),
                    )
                )
        if not candidates:
            raise ValueError("Behavioral probes require an entity set with a scalar property.")
        _, _, self.name, self.nullable, self.formats, self.field = max(
            candidates, key=lambda c: c[:3]
        )
        self.samples: dict[str, dict] = {}
        self.entries: list[dict] = []

    def observe(self, name: str, row: dict) -> None:
        """Reuse format evidence from ordinary population, even on later pages."""
        if name != self.name:
            return
        for kind, field in self.formats.items():
            if field not in self.samples and (shape := sample_format(kind, row.get(field))):
                self.samples[field] = shape

    def run(
        self,
        metadata: Path,
        service_url: str | None,
        options: RequestOptions,
        delay: float,
        remaining: int,
        budget: int,
        errors: bool,
        legacy: bool,
    ) -> dict:
        """Run serial controls before interpreting filters and count every retry."""
        if metadata.is_file() and not service_url:
            raise ValueError("Behavioral probes require a capture or --service-url.")
        uri, _ = population_source(metadata, service_url)
        validate_transport(uri, options, delay, None)
        root = uri.removesuffix("$metadata") + quote(self.name, safe="")
        limit = min(remaining, budget)
        metrics = PopulationMetrics(options, False)
        with open_transport(options, max(1.0, delay), limit, metrics=metrics) as http:

            client = ProbeClient(http, root, limit, self.name, self.entries)
            missing = [field for field in self.formats.values() if field not in self.samples]
            control = client.ask(
                "positive",
                "control",
                "True predicate and format sample",
                {"$filter": "1 eq 1", "$select": ",".join(missing) or self.field},
            )
            reused = sorted(self.samples)
            if control:
                self.observe(self.name, control[0])
            negative = client.ask(
                "negative",
                "control",
                "False predicate",
                {"$filter": "1 eq 0", "$select": self.field},
                "" if control else "no positive control",
            )
            reason = "" if control and negative == [] else "filters unconfirmed or set empty"
            for code, (predicate, _, _) in TESTS.items():
                if legacy and code == "decimal":
                    predicate = "1.0000000000000001M gt 1.0M"
                if legacy and code == "timestamp":
                    predicate = re.sub(r"(2020-\S+Z)", r"datetimeoffset'\1'", predicate)
                rows = client.ask(
                    code,
                    "comparison",
                    predicate,
                    {"$filter": predicate, "$select": self.field},
                    reason,
                )
                if rows is not None:
                    self.entries[-1].update(outcome="observed", result=bool(rows))

            field = self.nullable
            ends = []
            for direction in ("asc", "desc"):
                rows = client.ask(
                    "null_" + direction,
                    "ordering",
                    "NULL endpoint " + direction,
                    {"$orderby": field + " " + direction, "$select": field},
                    "" if field and control else "no nullable text or positive control",
                )
                if rows and field in rows[0]:
                    ends.append(rows[0][field] is None)
                    self.entries[-1].update(result=ends[-1], outcome="observed")
            if errors:
                client.ask(
                    "invalid_select",
                    "error",
                    "Reject an unknown property",
                    {"$select": "__ODataSQL_UnknownProperty"},
                )
            return {
                "scope": LIMIT,
                "budget": budget,
                "available_requests": remaining,
                "requests": http.requests,
                "signals": sorted(metrics.signals),
                "probes": self.entries,
                "samples": self.samples,
                "reused_samples": reused,
                "unsampled": sorted(set(self.formats.values()) - self.samples.keys()),
                "nulls_first": ends[0] if len(ends) == 2 and ends[0] != ends[1] else None,
            }


def replay(
    cursor: Any,
    evidence: dict,
    *,
    sqlite: bool = False,
    postgresql: bool = False,
    mysql: bool = False,
    oracle: bool = False,
    hana: bool = False,
) -> list[dict]:
    """Replay predicates against actual target defaults, independently of data fidelity."""
    results = []
    for item in evidence["probes"]:
        code = item["id"]
        if code not in TESTS or item["outcome"] != "observed":
            continue
        predicate = TESTS[code][2 if sqlite else 1]
        if postgresql:
            predicate = (
                "TIMESTAMPTZ '2020-01-01T00:00:00.0000001Z' > TIMESTAMPTZ '2020-01-01T00:00:00Z'"
                if code == "timestamp"
                else TESTS[code][2]
            )
        if mysql:
            predicate = (
                "CAST('2020-01-01 00:00:00.0000001' AS DATETIME(6)) > CAST('2020-01-01 00:00:00' AS DATETIME(6))"
                if code == "timestamp"
                else TESTS[code][2]
            )
        if oracle:
            predicate = (
                "TIMESTAMP '2020-01-01 00:00:00.0000001' > TIMESTAMP '2020-01-01 00:00:00'"
                if code == "timestamp"
                else TESTS[code][2]
            )
        if hana:
            predicate = (
                "TO_TIMESTAMP('2020-01-01 00:00:00.0000001','YYYY-MM-DD HH24:MI:SS.FF7') > TO_TIMESTAMP('2020-01-01 00:00:00','YYYY-MM-DD HH24:MI:SS')"
                if code == "timestamp"
                else TESTS[code][2]
            )
        actual = None
        if predicate:
            cursor.execute(
                f"SELECT CASE WHEN {predicate} THEN 1 ELSE 0 END"
                + (" FROM dual" if oracle else " FROM DUMMY" if hana else "")
            )
            actual = bool(cursor.fetchone()[0])
        results.append({"id": code, "source": item["result"], "target": actual})
    if evidence["nulls_first"] is not None:
        cursor.execute(
            "SELECT v FROM (SELECT CAST(NULL AS NVARCHAR(1)) AS v FROM DUMMY UNION ALL SELECT 'x' FROM DUMMY) AS t ORDER BY v ASC"
            if hana
            else (
                "SELECT v FROM (SELECT CAST(NULL AS VARCHAR2(1)) v FROM dual UNION ALL SELECT 'x' FROM dual) ORDER BY v ASC"
                if oracle
                else "SELECT v FROM (SELECT NULL AS v UNION ALL SELECT 'x') AS t ORDER BY v ASC"
            )
        )
        first = cursor.fetchone()[0]
        results.append(
            {"id": "nulls_first", "source": evidence["nulls_first"], "target": first is None}
        )
    for row in results:
        row["status"] = (
            "unknown"
            if row["target"] is None
            else "match" if row["source"] == row["target"] else "different"
        )
    return results


def sqlite_replay(evidence: dict) -> list[dict]:
    """Test SQLite's built-in literal comparisons without writing a database."""
    with closing(sqlite3.connect(":memory:")) as db:
        return replay(db.cursor(), evidence, sqlite=True)
