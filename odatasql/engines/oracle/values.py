"""Exact Oracle scalar choices and SQL expressions, including distinct empty values."""

from __future__ import annotations

import re
from decimal import Decimal

from odatasql import edm

from ..native.values import column, widen, wire_value

TYPES = {
    "Edm.Boolean": "NUMBER(1,0)",
    "Edm.Byte": "NUMBER(3,0)",
    "Edm.SByte": "NUMBER(3,0)",
    "Edm.Int16": "NUMBER(5,0)",
    "Edm.Int32": "NUMBER(10,0)",
    "Edm.Int64": "NUMBER(19,0)",
    "Edm.String": "CLOB",
    "Edm.Binary": "BLOB",
    "Edm.Stream": "BLOB",
    "Edm.Guid": "VARCHAR2(36 BYTE)",
    "Edm.Date": "DATE",
    "Edm.Single": "BINARY_FLOAT",
    "Edm.Double": "BINARY_DOUBLE",
}
TIME_FORMAT = 'YYYY-MM-DD"T"HH24:MI:SS.FF9'


def choose(field: dict, *, key: bool) -> dict:
    """Infer only domains that preserve the EDM range under standard Oracle string limits."""
    col = column(field, key, TYPES)
    primitive = col["primitive"]
    facets = col["facets"]
    if primitive == "Edm.Decimal":
        p, s = facets.get("Precision", ""), facets.get("Scale", "")
        if p.isdigit() and s.isdigit() and 1 <= int(p) <= 38 and 0 <= int(s) <= int(p):
            col["type"] = f"NUMBER({int(p)},{int(s)})"
        else:
            widen(col, "Unbounded or excessive precision. Decimal text sorts lexically.", "CLOB")
        col["alternatives"] = ["NUMBER", "CLOB"]
    elif primitive in ("Edm.DateTime", "Edm.DateTimeOffset"):
        precision = int(facets.get("Precision", "9"))
        if precision > 9:
            widen(col, "More than nine fractional digits require text.", "CLOB")
        else:
            zone = " WITH TIME ZONE" if primitive == "Edm.DateTimeOffset" else ""
            col["type"] = f"TIMESTAMP({precision}){zone}"
            if "Precision" not in facets:
                col["status"] = "defaulted"
        col["alternatives"] = ["CLOB"]
    elif primitive == "Edm.String":
        width = facets.get("MaxLength", "")
        if width.isdigit() and 0 < int(width) < 1000:
            col["type"] = f"VARCHAR2({int(width)+1} CHAR)"
        col["alternatives"] = ["VARCHAR2", "CLOB"]
        if field["storage"].get("fixed_length"):
            col["limitations"].append(
                "Variable storage retains supplied padding without adding spaces."
            )
    elif primitive not in TYPES:
        widen(
            col, "Text snapshot preserves the exposed spelling without native operations.", "CLOB"
        )
    if generated := field.get("store_generated_pattern"):
        col["generation"] = generated
        col["evidence"].append("StoreGeneratedPattern")
        if generated == "Identity" and primitive.startswith(("Edm.Int", "Edm.Byte", "Edm.SByte")):
            col["identity"] = True
            col["limitations"].append("BY DEFAULT identity with explicit keys and a new sequence.")
        else:
            col["limitations"].append("Writable snapshot of the generated value. No regeneration.")
    col["proposed_type"] = col["type"]
    return col


def encode(col: dict, value: object, *, legacy: bool) -> str | None:
    """Select a column-wide text fallback before any scripts are rendered."""
    text = wire_value(col, value, legacy=legacy, fractional_limit=9)
    if text is None:
        return None
    if col["type"] == "text":
        col["type"] = "CLOB"
    if col["type"].endswith("WITH TIME ZONE") and re.search(r"-(?:1[34]:|12:(?!00))", text):
        widen(col, "Offset outside Oracle's native negative zone range.", "CLOB")
    if (
        col["type"].startswith("VARCHAR2")
        and col["primitive"] == "Edm.String"
        and len(text) >= int(re.findall(r"\d+", col["type"])[1])
    ):
        widen(col, "Source text exceeds the selected character limit.", "CLOB")
    return text


def varchar(text: str) -> str:
    """Escape empty strings and literal leading SOH in scalar character storage."""
    return "\x01" + text if not text or text.startswith("\x01") else text


def raw(binary: bytes) -> bytes:
    """Keep empty indexed binary distinct from NULL using a reversible escape."""
    return b"\0" + binary if not binary or binary.startswith(b"\0") else binary


def chars(text: str) -> str:
    """Keep untrusted strings out of SQL syntax, including SQL*Plus substitution tokens."""
    return "UTL_RAW.CAST_TO_VARCHAR2(HEXTORAW('" + text.encode("utf8").hex() + "'))"


def timestamp(value: str, zone: bool) -> str:
    """Preserve nanoseconds without passing through a Python datetime."""
    suffix = ""
    if zone:
        offset = value[-1:] if value.upper().endswith("Z") else value[-6:]
        value = value[: -len(offset)]
        suffix = " " + ("+00:00" if offset.upper() == "Z" else offset)
    clock, _, fraction = value.partition(".")
    if len(clock) == 16:
        clock += ":00"
    normalized = clock.upper() + "." + fraction.ljust(9, "0") + suffix
    function = "TO_TIMESTAMP_TZ" if zone else "TO_TIMESTAMP"
    mask = TIME_FORMAT + (" TZH:TZM" if zone else "")
    return f"{function}({chars(normalized)},'{mask}')"


def literal(col: dict, value: str | None) -> str:
    """Return a safe literal or a locator for a subsequent chunked LOB write."""
    if value is None:
        return "NULL"
    kind = col["type"]
    if kind in ("BLOB", "CLOB"):
        return f"EMPTY_{kind}()"
    if kind.startswith("RAW"):
        data = raw(bytes.fromhex(value))
        if len(data) > 2000:
            raise ValueError("Indexed binary exceeds Oracle RAW capacity.")
        parts = [f"HEXTORAW('{data[i:i+900].hex()}')" for i in range(0, len(data), 900)]
        return parts[0] if len(parts) == 1 else "UTL_RAW.CONCAT(" + ",\n".join(parts) + ")"
    if kind.startswith("NUMBER"):
        number = Decimal(value)
        return format(number, "f") if number else "0"
    if kind.startswith("BINARY_"):
        floating = float(edm.PRIMITIVES[col["primitive"]].to_sql(value))
        return f"TO_{kind}('{floating!r}')"
    if kind == "DATE":
        return f"TO_DATE({chars(value)},'YYYY-MM-DD')"
    if kind.startswith("TIMESTAMP"):
        return timestamp(value, kind.endswith("WITH TIME ZONE"))
    text = varchar(value)
    if len(text.encode("utf8")) > 4000:
        raise ValueError("Oracle indexed character value exceeds 4000 bytes.")
    if len(text.encode()) > 1800:
        return " ||\n".join(chars(text[i : i + 240]) for i in range(0, len(text), 240))
    return chars(text)
