"""Reduce metadata and ordinary traffic to known signals without retaining payload values."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from decimal import Decimal

from odatasql.schema.namespaces import EDM

from .rules import DRIVERS, PRODUCTS, RULES, STORE_TYPES
from .source import split_name

CUSTOM = "http://schemas.microsoft.com/ado/2013/11/edm/customannotation"
ANNOTATION = "http://schemas.microsoft.com/ado/2009/02/edm/annotation"
SAP = "http://www.sap.com/Protocols/SAPData"
FORMATS = {
    "iis.header",
    "json.verbose",
    "json.light",
    "json.decimal",
    "json.number-string",
    "json.trailing-space",
    "json.microsoft-date",
    "json.offset",
    "error.inner",
    "error.odata",
    "http.odata-v4",
    "http.odata-v3",
    *(f"json.decimal-scale-{scale}" for scale in range(39)),
    *(f"json.fraction-{digits}" for digits in range(1, 13)),
}
TRAFFIC_RULES = FORMATS | {
    key
    for key, rule in RULES.items()
    if rule.family in {"header", "error", "driver", "library", "assembly", "host"}
    or key == "sap.gateway"
}


def identifiers(value: str) -> Iterator[str]:
    """Recognize technical signatures in provider, assembly or error contexts only."""
    text = value[:8192].casefold()
    for engine, markers in DRIVERS.items():
        if any(marker in text for marker in markers):
            yield f"driver.{engine}"
    if "microsoft.entityframeworkcore.sqlserver" in text:
        yield "driver.sqlserver"
    if "microsoft.entityframeworkcore" in text:
        yield "efcore.assembly"
    elif re.search(r"\bentityframework,\s*version=6\.", text):
        yield "ef6.assembly"
    elif "system.data.entity." in text or "identity.entityframework" in text:
        yield "ef.assembly"
    if "org.apache.olingo" in text or "apache olingo" in text or text.startswith("olingo/"):
        yield "olingo.library"
    if "sap gateway" in text or "sap netweaver gateway" in text:
        yield "sap.gateway"
    if "aspnetcore.odata" in text or "system.web.http.odata" in text or "aspnet.odata" in text:
        yield "aspnet.odata"


def annotation_signals(name: str, value: str) -> Iterator[str]:
    """Only product declarations can constitute direct database evidence."""
    namespace, local = split_name(name)
    key = local.rsplit(".", 1)[-1].casefold()
    if len(value) > 8192:
        return
    text = value.strip().casefold()
    if namespace == SAP:
        yield "sap.annotation"
    if namespace == CUSTOM and (
        local == "ClrType" or (local == "UseClrTypes" and text in ("true", "1"))
    ):
        yield "ef.clr"
    if namespace == ANNOTATION and local == "StoreGeneratedPattern":
        yield "ef.generated"
    if key in ("databaseengine", "databaseproduct", "dbms", "storeengine", "sourcedatabaseengine"):
        for engine, names in PRODUCTS.items():
            if text in names:
                yield f"product.{engine}"
    if key in ("storetype", "columntype", "databasetype", "dbtype", "storetypename"):
        base = re.sub(r"\s*\(\s*\d+\s*(?:,\s*\d+\s*)?\)$", "", text)
        for engine, types in STORE_TYPES.items():
            if base in types:
                yield f"store.{engine}"
    if key in (
        "provider",
        "providername",
        "databaseprovider",
        "assembly",
        "clrtype",
        "framework",
        "driver",
    ):
        yield from identifiers(value)


def metadata_evidence(source: dict) -> Iterator[tuple[str, str]]:
    """Locate each fact by document and original node, independent of schema normalization."""
    for number, doc in enumerate(source["documents"]):
        for scope in doc["namespace_declarations"]:
            if scope["uri"] == SAP:
                yield "sap.annotation", f"xml/{number}/{scope['scope']}"
        nodes = doc["nodes"]
        for index, node in enumerate(nodes):
            where = f"xml/{number}/{index}"
            attrs = node["attributes"]
            namespace, kind = split_name(node["name"])
            if (
                namespace in EDM
                and kind == "EntityContainer"
                and attrs.get("Name", "").endswith("DbContext")
            ):
                yield "ef.context", where
            if (
                namespace in EDM
                and kind == "Property"
                and attrs.get("Type") == "Edm.Binary"
                and attrs.get("ConcurrencyMode") == "Fixed"
                and attrs.get(f"{{{ANNOTATION}}}StoreGeneratedPattern") == "Computed"
            ):
                yield "sql.concurrency", where
            for key, value in attrs.items():
                for signal in annotation_signals(key, value):
                    yield signal, where
            name = attrs.get("Term", "") if kind == "Annotation" else node["name"]
            value = attrs.get("String", attrs.get("Value", node.get("text", "")))
            if kind == "Annotation" and len(node["children"]) == 1:
                child = nodes[node["children"][0]]
                if child["name"] == f"{{{namespace}}}String":
                    value = child.get("text", "")
            for signal in annotation_signals(name, value):
                yield signal, where


def header_signals(headers: Mapping) -> set[str]:
    """Read selected product and protocol headers, ignoring authentication and arbitrary headers."""
    result: set[str] = set()
    for name, value in headers.items():
        if not isinstance(value, str) or not isinstance(name, str):
            continue
        key = name.lower()
        text = value[:512].strip().lower()
        if key in ("server", "x-powered-by", "x-database-engine", "x-database-product"):
            result.update(identifiers(text))
            if "asp.net" in text:
                result.add("aspnet.header")
            if "microsoft-iis" in text:
                result.add("iis.header")
            for engine, names in PRODUCTS.items():
                if text in names:
                    result.add(f"header.{engine}")
        if key == "odata-version" and text.startswith("4."):
            result.add("http.odata-v4")
        if key == "dataserviceversion" and text.startswith("3."):
            result.add("http.odata-v3")
    return result


def row_signals(rows: Iterable[dict]) -> set[str]:
    """Bound passive sampling and keep only serialization categories, never field values."""
    result: set[str] = set()
    for row in rows:
        meta = row.get("__metadata")
        if isinstance(meta, dict) and isinstance(meta.get("type"), str):
            result.update(identifiers(meta["type"]))
        for key, value in row.items():
            if isinstance(value, Decimal):
                result.add("json.decimal")
                exponent = value.as_tuple().exponent
                if isinstance(exponent, int) and -38 <= exponent <= 0:
                    result.add(f"json.decimal-scale-{-exponent}")
            if not isinstance(value, str):
                continue
            if key in ("$type", "@odata.type", "odata.type"):
                result.update(identifiers(value))
            if value.endswith(" "):
                result.add("json.trailing-space")
            if len(value) > 128:
                continue
            if value.startswith("/Date("):
                result.add("json.microsoft-date")
            elif re.fullmatch(r"-?\d+(?:\.\d+)?", value):
                result.add("json.number-string")
                if "." in value and (scale := len(value.rpartition(".")[2])) <= 38:
                    result.add(f"json.decimal-scale-{scale}")
            elif match := re.fullmatch(
                r"(?:-?\d+-\d\d-\d\dT)?\d\d:\d\d:\d\d(?:\.(\d{1,12}))?(Z|[+-]\d\d:\d\d)?", value
            ):
                if match[1]:
                    result.add(f"json.fraction-{len(match[1])}")
                if match[2]:
                    result.add("json.offset")
    return result


def body_signals(raw: bytes, *, error: bool) -> set[str]:
    """Inspect a bounded buffered response. Malformed bodies cannot interrupt capture."""
    if not raw or len(raw) > 262144 or not raw.lstrip().startswith(b"{"):
        return set()
    try:
        payload = json.loads(raw, parse_float=Decimal)
    except (ValueError, RecursionError, ArithmeticError):
        return set()
    if not isinstance(payload, dict):
        return set()
    if not error:
        verbose = isinstance(payload.get("d"), dict)
        rows = payload["d"].get("results") if verbose else payload.get("value")
        if not isinstance(rows, list):
            return set()
        return {"json.verbose" if verbose else "json.light"} | row_signals(
            row for row in rows[:32] if isinstance(row, dict)
        )
    current = payload.get("error", payload.get("odata.error"))
    result: set[str] = set()
    for depth in range(5):
        if not isinstance(current, dict):
            break
        result.add("error.inner" if depth else "error.odata")
        for key in ("type", "exceptiontype", "code", "message"):
            text = current.get(key)
            if isinstance(text, dict):
                text = text.get("value")
            if isinstance(text, str):
                result.update(identifiers(text))
                for engine, names in PRODUCTS.items():
                    if any(
                        re.search(r"\b" + re.escape(name) + r"\b", text[:8192], re.I)
                        for name in names
                    ):
                        result.add(f"error.{engine}")
        current = current.get(
            "innererror", current.get("internalexception", current.get("innerError"))
        )
    # An exception naming both a driver and its product is a single clue.
    for engine in DRIVERS:
        if f"driver.{engine}" in result:
            result.discard(f"error.{engine}")
    return result


def known_signals(values: object) -> set[str]:
    """Discard unrecognized or malformed fields from untrusted saved evidence."""
    if not isinstance(values, (list, set, tuple)):
        return set()
    return {value for value in values if isinstance(value, str) and value in TRAFFIC_RULES}


def capture_evidence(manifest: dict | None) -> set[str]:
    """Accept older captures with just response headers as well as reduced observations."""
    result: set[str] = set()
    for record in (manifest or {}).get("requests", []):
        if record.get("external_metadata") or (
            record.get("label") == "metadata-route" and "signals" not in record
        ):
            continue
        headers = record.get("response_headers")
        if isinstance(headers, dict):
            result.update(header_signals(headers))
        result.update(known_signals(record.get("signals")))
    return result
