"""Shared native column evidence and exact wire-value validation."""

from __future__ import annotations

import math
import re
from decimal import Decimal

from odatasql import edm

from .declarations import STORE_NAMES


def widen(col: dict, reason: str, kind: str = "text") -> None:
    """Switch the entire column before emitting any SQL, including earlier records."""
    col.update(type=kind, status="fallback")
    if reason not in col["limitations"]:
        col["limitations"].append(reason)


def column(field: dict, key: bool, types: dict[str, str]) -> dict:
    """Collect primitive, facet and source-store evidence independently of the target."""
    storage = field["storage"]
    primitive = storage["primitive"]
    facets = {**field["facets"], **storage.get("effective_facets", {})}
    hints = sorted(
        {
            v.strip()
            for k, v in facets.items()
            if v.strip()
            if k.rsplit("}", 1)[-1].lower() in STORE_NAMES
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
        "type": types.get(primitive, "text"),
    }
    if "enumeration" in field:
        col["enum"] = field["enumeration"]
    for k in ("Precision", "Scale", "MaxLength", "FixedLength", "Unicode", "ConcurrencyMode"):
        if k in facets:
            col["evidence"].append(k)
    return col


def wire_value(col: dict, value: object, *, legacy: bool, fractional_limit: int = 6) -> str | None:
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
        elif col["type"].startswith(("numeric", "decimal(", "NUMBER(", "DECIMAL(")):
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
            if fraction and len(fraction[1]) > min(
                fractional_limit, int(col["facets"].get("Precision", str(fractional_limit)))
            ):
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
    return text
