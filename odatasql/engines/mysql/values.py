"""Select lossless MySQL-family column types and encode exact scalars."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal

from odatasql import edm

from ..native.values import column, widen, wire_value

TYPES = {
    "Edm.Byte": "tinyint unsigned",
    "Edm.SByte": "tinyint",
    "Edm.Int16": "smallint",
    "Edm.Int32": "int",
    "Edm.Int64": "bigint",
    "Edm.Boolean": "tinyint",
    "Edm.Guid": "varchar(36)",
    "Edm.Binary": "longblob",
    "Edm.Stream": "longblob",
    "Edm.String": "longtext",
    "Edm.Double": "double",
    "Edm.Single": "double",
    "Edm.Date": "date",
}


def choose(field: dict, *, key: bool, dialect: str) -> dict:
    """Use explicit decimal domains and the server's fractional-second ceiling."""
    col = column(field, key, TYPES)
    kind = col["primitive"]
    facets = col["facets"]
    if kind == "Edm.Decimal":
        p, s = facets.get("Precision", ""), facets.get("Scale", "")
        limit = 30 if dialect == "mysql" else 38
        if p.isdigit() and s.isdigit() and 1 <= int(p) <= 65 and int(s) <= min(limit, int(p)):
            col["type"] = f"decimal({int(p)},{int(s)})"
        else:
            widen(col, "No safe bounded decimal domain. Text sorts lexically.")
        col["alternatives"] = ["decimal", "longtext"]
    elif kind in ("Edm.DateTimeOffset", "Edm.DateTime", "Edm.TimeOfDay"):
        precision = int(facets.get("Precision", "6"))
        if precision > 6:
            widen(col, "Fractional precision exceeds six digits.")
        else:
            base = "time" if kind == "Edm.TimeOfDay" else "datetime"
            col["type"] = f"{base}({precision})"
            if "Precision" not in facets:
                col["status"] = "defaulted"
        col["alternatives"] = ["longtext"]
    elif kind in {"Edm.String", "Edm.Binary"}:
        width = facets.get("MaxLength", "")
        if width.isdigit() and 0 < int(width) <= 1024:
            col["type"] = ("varchar" if kind == "Edm.String" else "varbinary") + f"({int(width)})"
        if field["storage"].get("fixed_length"):
            col["limitations"].append("Variable storage preserves padding without adding bytes.")
    elif kind not in TYPES:
        widen(col, "Text preserves the exposed representation without native operations.")
    if col["type"] == "text":
        col["type"] = "longtext"
    if generated := field.get("store_generated_pattern"):
        col["generation"] = generated
        col["evidence"].append("StoreGeneratedPattern")
        if generated == "Identity" and kind in (
            "Edm.Byte",
            "Edm.SByte",
            "Edm.Int16",
            "Edm.Int32",
            "Edm.Int64",
        ):
            col["identity"] = True
            col["limitations"].append(
                "AUTO_INCREMENT preserves explicit keys. Original seed and increment unknown."
            )
        else:
            col["limitations"].append("Writable snapshot of generated values. No regeneration.")
    col["proposed_type"] = col["type"]
    return col


def encode(col: dict, value: object, *, legacy: bool) -> str | None:
    """Inspect the whole column before narrowing index domains or casting values."""
    text = wire_value(col, value, legacy=legacy)
    if text is None:
        return None
    if col["type"] == "text":
        col["type"] = "longtext"
    kind = col["type"]
    if kind.startswith(("datetime", "date")) and (
        not re.match(r"[1-9]\d{3}-", text)
        or (col["primitive"] == "Edm.DateTimeOffset" and edm.DateTimeOffset.instant(text)[0] < 1000)
    ):
        widen(col, "Calendar outside the native date domain.", "longtext")
    if kind.startswith(("varchar", "varbinary")):
        size = len(text) // 2 if kind.startswith("varbinary") else len(text)
        if size > int(kind.split("(")[1][:-1]):
            widen(
                col,
                "Value exceeds the proposed width.",
                "longblob" if kind.startswith("varbinary") else "longtext",
            )
    if kind.startswith("double") and 0 < abs(float(text)) < 2.2250738585072014e-308:
        widen(col, "Subnormal floating value preserved as text.", "longtext")
    return text


def offset(value: str) -> str:
    """Extract the original zone spelling without recording a source value in reports."""
    return value[-1] if value.upper().endswith("Z") else value[-6:]


def string(value: str | None) -> str:
    """Serialize text independently of the session's backslash and quote modes."""
    return "NULL" if value is None else f"CONVERT(X'{value.encode('utf8').hex()}' USING utf8mb4)"


def literal(col: dict, value: str | None) -> str:
    """Produce an injection-safe scalar and preserve empty strings and binary values."""
    if value is None:
        return "NULL"
    kind = col["type"]
    if col.get("indexed") and kind.startswith("var"):
        size = len(value) // 2 if kind.startswith("varbinary") else len(value)
        if size > int(kind.split("(")[1][:-1]):
            raise ValueError("Value exceeds the lossless InnoDB key width.")
    if kind.startswith(("longblob", "varbinary")):
        return f"X'{bytes.fromhex(value).hex()}'"
    if kind.startswith("decimal"):
        return format(Decimal(value), "f")
    if kind == "double":
        return repr(float(edm.PRIMITIVES[col["primitive"]].to_sql(value)))
    if kind.startswith(("tinyint", "smallint", "int", "bigint")):
        return str(int(value))
    if "offset_column" in col:
        value = (
            datetime.fromisoformat(value.upper())
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
            .isoformat(" ")
        )
    return string(value)
