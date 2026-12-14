"""PostgreSQL type choices and exact, injection-safe scalar serialization."""

from __future__ import annotations

from odatasql import edm

from ..native.values import column, widen, wire_value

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


def choose(field: dict, *, key: bool) -> dict:
    """Select a PostgreSQL domain from EDM facets, keeping source evidence separate."""
    col = column(field, key, TYPES)
    primitive = col["primitive"]
    storage = field["storage"]
    facets = col["facets"]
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
    """Apply PostgreSQL-specific width and NUL fallbacks."""
    text = wire_value(col, value, legacy=legacy)
    if text is None:
        return None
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
