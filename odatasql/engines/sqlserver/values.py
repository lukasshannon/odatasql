"""Select native snapshot types and guard every conversion before emitting T-SQL."""

from __future__ import annotations

import math
import re
from decimal import Decimal

from odatasql import edm

TYPES = {
    "Edm.Boolean": "bit",
    "Edm.Byte": "tinyint",
    "Edm.SByte": "smallint",
    "Edm.Int16": "smallint",
    "Edm.Int32": "int",
    "Edm.Int64": "bigint",
    "Edm.Single": "real",
    "Edm.Double": "float(53)",
    "Edm.Guid": "uniqueidentifier",
    "Edm.Date": "date",
    "Edm.DateTime": "datetime2",
    "Edm.DateTimeOffset": "datetimeoffset",
    "Edm.TimeOfDay": "time",
    "Edm.Binary": "varbinary",
    "Edm.Stream": "varbinary",
    "Edm.String": "nvarchar",
    "Edm.Decimal": "decimal",
}
TEMPORAL = {"date", "datetime2", "datetimeoffset", "time"}


def choose(field: dict, *, key: bool) -> dict:
    """Build a column decision from the resolved EDM domain, never from arbitrary SQL text."""
    primitive = field["storage"]["primitive"]
    facets = {**field["facets"], **field["storage"].get("effective_facets", {})}
    base = TYPES.get(primitive, "nvarchar")
    column: dict = {
        "edm": field["type"],
        "primitive": primitive,
        "facets": facets,
        "type": base,
        "status": "inferred",
        "alternatives": [],
        "limitations": [],
        "evidence": [primitive],
        "key": key,
        "identity": False,
    }
    observed = [
        value
        for name, value in facets.items()
        if name.rsplit("}", 1)[-1].lower() in ("storetype", "storetypename", "columntype", "dbtype")
    ]
    column["source_store"] = (
        {"status": "observed", "types": observed} if observed else {"status": "unknown"}
    )
    if "enumeration" in field:
        column["enum"] = field["enumeration"]
    for name in ("MaxLength", "Scale", "Precision", "FixedLength", "Unicode", "ConcurrencyMode"):
        if name in facets:
            column["evidence"].append(name)
    if base in {"nvarchar", "varbinary"}:
        size = facets.get("MaxLength", "")
        maximum = 4000 if base == "nvarchar" else 8000
        limit = int(size) if size.isdigit() and len(size) < 9 else 0
        if key and (not limit or limit > maximum):
            limit = 450 if base == "nvarchar" else 900
            column["status"] = "defaulted"
            column["limitations"].append("Bounded index key. Longer values fail before loading.")
        fixed = field["storage"].get("fixed_length") and limit and limit <= maximum
        if fixed:
            base = "nchar" if base == "nvarchar" else "binary"
        column["type"] = f"{base}({limit if 0<limit<=maximum else 'max'})"
        if not size:
            column["status"] = "defaulted"
        if primitive == "Edm.String":
            column["alternatives"] = (
                ["varchar", "char"]
                if facets.get("Unicode") in ("false", "0")
                else ["nchar", "nvarchar"]
            )
        elif primitive not in ("Edm.Binary", "Edm.Stream"):
            column["limitations"].append(
                "Text snapshot preserves interval units or spatial representation without native operations."
            )
    elif base == "decimal":
        precision, scale = facets.get("Precision", ""), facets.get("Scale", "")
        if (
            precision.isdigit()
            and scale.isdigit()
            and len(precision) < 4
            and len(scale) < 4
            and 0 <= int(scale) <= int(precision) <= 38
            and int(precision)
        ):
            column["type"] = f"decimal({int(precision)},{int(scale)})"
            column["alternatives"] = ["numeric"]
        else:
            fallback(
                column, "No bounded SQL decimal domain covers the declared precision and scale."
            )
    elif base in TEMPORAL and base != "date":
        digits = int(facets.get("Precision", "7"))
        column["alternatives"] = ["nvarchar(max)"]
        if base == "datetime2":
            column["alternatives"].append("datetime")
        if digits > 7:
            fallback(column, "Fractional precision exceeds seven digits.")
        else:
            column["type"] = f"{base}({digits})"
            if "Precision" not in facets:
                column["status"] = "defaulted"
    generated = field.get("store_generated_pattern")
    if generated:
        column["generation"] = generated
        column["evidence"].append("StoreGeneratedPattern")
        if generated == "Identity" and base in ("int", "bigint", "tinyint", "smallint"):
            column["identity"] = True
            column["limitations"].append(
                "Target identity seed and increment default to 1. Source values are inserted explicitly."
            )
        elif generated in ("Identity", "Computed"):
            column["limitations"].append(
                "Writable snapshot. Original generation expression is unknown."
            )
            if primitive == "Edm.Binary" and facets.get("ConcurrencyMode") == "Fixed":
                column["alternatives"].append("rowversion")
    column["proposed_type"] = column["type"]
    return column


def fallback(column: dict, reason: str) -> None:
    """Widen the entire column before publishing any script."""
    column["type"] = "nvarchar(450)" if column["key"] else "nvarchar(max)"
    column["status"] = "fallback"
    if reason not in column["limitations"]:
        column["limitations"].append(reason)


def temporal_fits(value: str) -> bool:
    """Check the SQL calendar, fractional precision and both local and UTC year ranges."""
    if "T" in value.upper() or ":" not in value:
        if not re.match(r"(?!0000)\d{4}-", value):
            return False
    if re.search(r"\.\d{8}", value):
        return False
    if "T" in value.upper() and re.search(r"(Z|[+-]\d\d:\d\d)$", value, re.I):
        year, _ = edm.DateTimeOffset.instant(value)
        if not 1 <= year <= 9999 or re.search(r"[+-]14:(?!00)", value):
            return False
    return True


def encode(column: dict, value: object, *, legacy: bool) -> str | None:
    """Preserve exact source spelling in the private comparison stream where applicable."""
    if value is None:
        if not column["nullable"]:
            raise ValueError("Required field is null")
        return None
    primitive = edm.PRIMITIVES[column["primitive"]]
    if issubclass(primitive, edm.Binary):
        if isinstance(value, bytes):
            binary = value
        elif isinstance(value, str):
            binary = (edm.Binary.from_base64 if legacy else edm.Binary.from_base64url)(value)
        else:
            raise ValueError("Invalid binary")
        check_width(column, len(binary), binary=True)
        return binary.hex()
    if primitive is edm.Decimal:
        if isinstance(value, float):
            raise ValueError("Decimal requires exact input")
        number = Decimal(str(value))
        if number.is_zero() and number.is_signed():
            fallback(column, "Signed decimal zero requires text storage.")
        if column["type"].startswith("decimal"):
            p, s = map(int, re.findall(r"\d+", column["type"]))
            if (
                not number.is_finite()
                or (number and number.adjusted() >= p - s)
                or int(number.as_tuple().exponent) < -s
            ):
                fallback(column, "Numeric value or observed scale exceeds the native domain.")
        text = str(value)
    elif issubclass(primitive, edm.Floating):
        encoded = primitive.to_sql(str(value))
        if encoded == 0 and Decimal(str(value)) != 0:
            fallback(column, "The source number would underflow to zero.")
        if isinstance(encoded, str) or (
            isinstance(encoded, float) and 0 < abs(encoded) < 2.2250738585072014e-308
        ):
            fallback(column, "Non-finite, subnormal or signed zero requires a text snapshot.")
        text = str(value)
    elif issubclass(primitive, edm.Temporal):
        if not isinstance(value, str):
            raise ValueError("Invalid temporal value")
        text = value
        if legacy and re.fullmatch(r"/Date\(-?\d+(?:[+-]\d{4})?\)/", value):
            fallback(column, "Preserved the legacy wire timestamp and offset.")
        else:
            primitive.to_sql(text)
            if column["type"].split("(")[0] in TEMPORAL:
                digits = re.search(r"\.(\d+)", text)
                if not temporal_fits(text) or (digits and len(digits[1]) > int(column["type"][-2])):
                    fallback(column, "Timestamp exceeds the SQL calendar or target precision.")
    elif primitive is edm.Guid:
        text = str(value)
        if primitive.to_sql(text) != text.lower():
            fallback(column, "Noncanonical GUID spelling preserved as text.")
    elif issubclass(primitive, edm.SpatialText):
        if not isinstance(value, str):
            raise ValueError("Spatial input requires EWKT")
        text = primitive.to_sql(value, facets=column["facets"])
    else:
        text = str(primitive.to_sql(value))
    if column["type"].startswith("n"):
        check_width(column, len(text.encode("utf-16-le")) // 2, binary=False)
    return text


def check_width(column: dict, size: int, *, binary: bool) -> None:
    """Check bytes or UTF-16 units, including trailing spaces and supplementary characters."""
    sql = column["type"]
    if "(max)" in sql:
        return
    width = int(sql.split("(")[1][:-1])
    if size > width and column["key"]:
        raise ValueError("Value exceeds SQL index width")
    if size > width or (size != width and sql.startswith(("binary", "nchar"))):
        column["type"] = (
            "varbinary" if binary else "nvarchar"
        ) + f"({width if size<width else 'max'})"
        column["status"] = "fallback"
        column["limitations"].append("Variable storage prevents truncation or added padding.")


def literal(column: dict, value: str | None) -> str:
    """Use UTF-16 hex for text so control characters and SQL syntax are always data."""
    if value is None:
        return "NULL"
    base = column["type"].split("(")[0]
    if base in ("binary", "varbinary"):
        return "0x" + bytes.fromhex(value).hex()
    if base == "decimal":
        exact = Decimal(value)
        return format(exact, "f") if exact else "0"
    if base in ("float", "real"):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("Invalid native float")
        return repr(number) + "E0" if "e" not in repr(number) else repr(number)
    if base in ("int", "smallint", "tinyint", "bigint", "bit"):
        return str(int(value))
    return "CONVERT(nvarchar(max),0x" + value.encode("utf-16-le").hex() + ")"
