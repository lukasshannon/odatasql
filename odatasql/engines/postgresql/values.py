"""PostgreSQL type choices and exact, injection-safe scalar serialization."""

from __future__ import annotations

import math
import re
from decimal import Decimal

from odatasql import edm

TYPES = {
    "Edm.Boolean": "boolean",
    "Edm.Byte": "smallint",
    "Edm.SByte": "smallint",
    "Edm.Int16": "smallint",
    "Edm.Int32": "integer",
    "Edm.Int64": "bigint",
    "Edm.Guid": "uuid",
    "Edm.Single": "real",
    "Edm.Double": "double precision",
    "Edm.Binary": "bytea",
    "Edm.Stream": "bytea",
    "Edm.Date": "date",
    "Edm.Decimal": "numeric",
    "Edm.String": "text",
}
CLOCKS = {"Edm.DateTime": "timestamp", "Edm.DateTimeOffset": "timestamp", "Edm.TimeOfDay": "time"}


def widen(col: dict, reason: str, kind: str = "text") -> None:
    """Switch the entire column before emitting any SQL, including earlier records."""
    col.update(type=kind, status="fallback")
    if reason not in col["limitations"]:
        col["limitations"].append(reason)


def choose(field: dict, *, key: bool) -> dict:
    """Select a PostgreSQL domain from EDM facets, keeping source evidence separate."""
    storage = field["storage"]
    primitive = storage["primitive"]
    facets = {**field["facets"], **storage.get("effective_facets", {})}
    hints = sorted(
        {
            v
            for k, v in facets.items()
            if k.rsplit("}", 1)[-1].lower()
            in {"storetype", "storetypename", "columntype", "databasetype", "dbtype"}
        }
    )
    col: dict = {
        "edm": field["type"],
        "primitive": primitive,
        "facets": facets,
        "key": key,
        "source_store": {
            "status": "observed" if len(hints) == 1 else "conflicting" if hints else "unknown",
            "types": hints,
        },
        "evidence": [primitive],
        "limitations": [],
        "alternatives": [],
        "identity": False,
        "status": "inferred",
        "type": TYPES.get(primitive, "text"),
    }
    if "enumeration" in field:
        col["enum"] = field["enumeration"]
    for k in ("Precision", "Scale", "MaxLength", "FixedLength", "ConcurrencyMode"):
        if k in facets:
            col["evidence"].append(k)
    if primitive == "Edm.Decimal":
        p, s = facets.get("Precision", ""), facets.get("Scale", "")
        if p.isdigit() and s.isdigit() and 0 <= int(s) <= int(p) <= 1000 and int(p):
            col["type"] = f"numeric({int(p)},{int(s)})"
        col["alternatives"] = ["numeric", "text"]
    elif primitive in CLOCKS:
        digits = int(facets.get("Precision", "6"))
        zone = "with" if primitive == "Edm.DateTimeOffset" else "without"
        col["type"] = f"{CLOCKS[primitive]}({min(6,digits)}) {zone} time zone"
        if digits > 6:
            widen(col, "Fractional precision exceeds six digits.")
        elif "Precision" not in facets:
            col["status"] = "defaulted"
        col["alternatives"] = ["text"]
    elif primitive == "Edm.String":
        size = facets.get("MaxLength", "")
        if size.isdigit() and 0 < int(size) <= 10485760:
            col["type"] = f"character varying({int(size)})"
        col["alternatives"] = ["text", "character varying"]
        if storage.get("fixed_length"):
            col["limitations"].append(
                "Variable storage retains supplied padding without adding spaces."
            )
    elif primitive not in TYPES:
        widen(col, "Text preserves the exposed representation without native operations.")
    if generated := field.get("store_generated_pattern"):
        col["generation"] = generated
        col["evidence"].append("StoreGeneratedPattern")
        if generated == "Identity" and col["type"] in ("integer", "bigint", "smallint"):
            col["identity"] = True
            col["limitations"].append(
                "BY DEFAULT identity with explicit source values and increment one."
            )
        else:
            col["limitations"].append(
                "Writable snapshot of a generated value. Source expression unknown."
            )
    col["proposed_type"] = col["type"]
    return col


def encode(col: dict, value: object, *, legacy: bool) -> str | None:
    """Validate one wire value and retain its comparison spelling in the private spool."""
    if value is None:
        if not col["nullable"]:
            raise ValueError("Required field is null.")
        return None
    primitive = edm.PRIMITIVES[col["primitive"]]
    if issubclass(primitive, edm.Binary):
        if isinstance(value, bytes):
            return value.hex()
        if not isinstance(value, str):
            raise ValueError("Invalid binary.")
        return (edm.Binary.from_base64 if legacy else edm.Binary.from_base64url)(value).hex()
    if primitive is edm.Decimal:
        if isinstance(value, (bool, float)):
            raise ValueError("Expected exact decimal.")
        number = Decimal(str(value))
        text = str(value)
        if not number.is_finite() or (number.is_zero() and number.is_signed()):
            widen(col, "Special decimal spelling preserved as text.")
        elif col["type"].startswith("numeric"):
            size = re.findall(r"\d+", col["type"])
            scale = max(0, -int(number.as_tuple().exponent))
            whole = max(0, number.adjusted() + 1) if number else 0
            if (
                whole > 131072
                or scale > 16383
                or (size and (scale > int(size[1]) or whole > int(size[0]) - int(size[1])))
            ):
                widen(col, "Observed digits exceed the numeric domain.")
    elif issubclass(primitive, edm.Temporal):
        if not isinstance(value, str):
            raise ValueError("Invalid temporal value.")
        text = value
        if legacy and re.fullmatch(r"/Date\(-?\d+(?:[+-]\d{4})?\)/", value):
            widen(col, "Legacy wire timestamp retained.")
        else:
            primitive.to_sql(text)
            fraction = re.search(r"\.(\d+)", text)
            if primitive is not edm.TimeOfDay and not re.match(r"(?!0000)\d{4}-", text):
                widen(col, "Calendar outside portable driver range.")
            if (
                primitive is edm.DateTimeOffset
                and not 1 <= edm.DateTimeOffset.instant(text)[0] <= 9999
            ):
                widen(col, "UTC conversion outside portable driver range.")
            if fraction and len(fraction[1]) > min(6, int(col["facets"].get("Precision", "6"))):
                widen(col, "Observed timestamp requires greater precision.")
    elif issubclass(primitive, edm.Floating):
        converted = primitive.to_sql(str(value))
        text = str(value)
        if (
            isinstance(converted, str)
            or (converted == 0 and Decimal(text) != 0)
            or not math.isfinite(float(converted))
        ):
            widen(col, "Special or underflowing floating value retained as text.")
    elif issubclass(primitive, edm.SpatialText):
        if not isinstance(value, str):
            raise ValueError("Expected EWKT.")
        text = primitive.to_sql(value, facets=col["facets"])
    else:
        text = str(primitive.to_sql(value))
    if "\0" in text:
        widen(col, "NUL requires UTF-8 bytea storage.", "bytea")
    elif col["type"].startswith("character varying") and len(text) > int(
        col["facets"]["MaxLength"]
    ):
        widen(col, "Observed text exceeds the declared width.")
    return text


def literal(col: dict, value: str | None) -> str:
    """Generate only fixed SQL templates, typed casts and hex-encoded payloads."""
    if value is None:
        return "NULL"
    if col["primitive"] in ("Edm.Binary", "Edm.Stream"):
        return f"decode('{bytes.fromhex(value).hex()}','hex')"
    if col["type"] in ("real", "double precision"):
        value = str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    binary = f"decode('{value.encode('utf8').hex()}','hex')"
    if col["type"] == "bytea":
        return binary
    return f"convert_from({binary},'UTF8')::{col['type']}"
