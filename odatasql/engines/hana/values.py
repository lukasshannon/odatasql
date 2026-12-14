"""Exact HANA domains and safe scalar expressions for native scripts."""

from decimal import Decimal

from odatasql import edm

from ..native.values import column, widen, wire_value

TYPES = {
    "Edm.Boolean": "TINYINT",
    "Edm.Byte": "TINYINT",
    "Edm.SByte": "SMALLINT",
    "Edm.Int16": "SMALLINT",
    "Edm.Int32": "INTEGER",
    "Edm.Int64": "BIGINT",
    "Edm.String": "NCLOB",
    "Edm.Binary": "BLOB",
    "Edm.Stream": "BLOB",
    "Edm.Guid": "NVARCHAR(36)",
    "Edm.Date": "DATE",
    "Edm.Single": "REAL",
    "Edm.Double": "DOUBLE",
    "Edm.DateTimeOffset": "TIMESTAMP",
    "Edm.DateTime": "TIMESTAMP",
    "Edm.TimeOfDay": "TIME",
}
MASK = "YYYY-MM-DD HH24:MI:SS.FF7"


def choose(field: dict, *, key: bool) -> dict:
    """Choose a native domain from the declared facets before inspecting rows."""
    col = column(field, key, TYPES)
    p = col["primitive"]
    facets = col["facets"]
    if p == "Edm.Decimal":
        precision, scale = facets.get("Precision", ""), facets.get("Scale", "")
        if (
            precision.isdigit()
            and scale.isdigit()
            and 0 <= int(scale) <= int(precision) <= 38
            and int(precision) > 0
        ):
            col["type"] = f"DECIMAL({int(precision)},{int(scale)})"
        else:
            widen(col, "No exact bounded decimal domain.", "NCLOB")
        col["alternatives"] = ["DECIMAL", "NCLOB"]
    elif p in ("Edm.String", "Edm.Binary"):
        width = facets.get("MaxLength", "")
        if width.isdigit() and 0 < int(width) <= 5000:
            kind = "NVARCHAR" if p == "Edm.String" else "VARBINARY"
            col["type"] = f"{kind}({int(width)})"
        if field["storage"].get("fixed_length"):
            col["limitations"].append("Variable width preserves supplied padding.")
    elif col["type"] in ("TIMESTAMP", "TIME"):
        if int(facets.get("Precision", "0")) > (7 if col["type"] == "TIMESTAMP" else 0):
            widen(col, "Fraction exceeds HANA temporal precision.", "NCLOB")
        col["alternatives"] = ["NCLOB"]
    elif p not in TYPES:
        widen(col, "Preserve exposed spelling without native operations.", "NCLOB")
    if generated := field.get("store_generated_pattern"):
        col["generation"] = generated
        col["evidence"].append("StoreGeneratedPattern")
        if generated == "Identity" and p in ("Edm.Int32", "Edm.Int64", "Edm.Int16"):
            col["identity"] = True
            col["limitations"].append(
                "New BY DEFAULT identity. Original sequence settings unknown."
            )
        else:
            col["limitations"].append("Writable snapshot without regeneration.")
    col["proposed_type"] = col["type"]
    return col


def units(value: str) -> int:
    """Count UTF-16 code units, including both halves of supplementary characters."""
    return len(value.encode("utf-16-le")) // 2


def encode(col: dict, value: object, *, legacy: bool) -> str | None:
    """Widen the entire column when any observed value exceeds its domain."""
    text = wire_value(col, value, legacy=legacy, fractional_limit=7)
    if text is None:
        return None
    kind = col["type"]
    if kind == "text":
        col["type"] = "NCLOB"
    elif kind.startswith(("NVARCHAR", "VARBINARY")):
        binary = kind.startswith("VARBINARY")
        if (len(text) // 2 if binary else units(text)) > int(kind.split("(")[1][:-1]):
            widen(col, "Value exceeds declared length.", "BLOB" if binary else "NCLOB")
    elif kind == "TIME" and "." in text:
        widen(col, "Fractional time requires text.", "NCLOB")
    elif kind in ("DOUBLE", "REAL") and 0 < abs(float(text)) < (
        2.2250738585072014e-308 if kind == "DOUBLE" else 1.1754943508222875e-38
    ):
        widen(col, "Preserve subnormal floating value.", "NCLOB")
    return text


def zone(value: str) -> str:
    """Keep the original offset spelling separate from the local timestamp."""
    return value[-1:] if value.upper().endswith("Z") else value[-6:]


def cesu8(value: str) -> bytes:
    """Encode UTF-16 code units separately for HANA BINTOSTR."""
    if all(ord(c) <= 0xFFFF for c in value):
        return value.encode("utf8")
    data = value.encode("utf-16-be")
    return b"".join(
        chr(int.from_bytes(data[i : i + 2], "big")).encode("utf8", "surrogatepass")
        for i in range(0, len(data), 2)
    )


def literal(col: dict, value: str | None) -> str:
    """Generate a value expression without placing untrusted text in SQL syntax."""
    if value is None:
        return "NULL"
    kind = col["type"]
    if kind.startswith(("VARBINARY", "NVARCHAR")):
        length = len(value) // 2 if kind.startswith("VARBINARY") else units(value)
        if length > int(kind.split("(")[1][:-1]):
            raise ValueError("HANA key exceeds its lossless width.")
    if kind.startswith(("VARBINARY", "BLOB")):
        return f"X'{bytes.fromhex(value).hex()}'"
    if kind.startswith("DECIMAL"):
        number = Decimal(value)
        return format(number, "f") if number else "0"
    if kind.endswith("INT") or kind == "INTEGER":
        return str(int(value))
    if kind in ("REAL", "DOUBLE"):
        return repr(float(edm.PRIMITIVES[col["primitive"]].to_sql(value)))
    if kind == "TIMESTAMP":
        if "offset_column" in col:
            value = value[: -len(zone(value))]
        clock, _, digits = value.partition(".")
        value = clock.upper().replace("T", " ") + "." + digits.ljust(7, "0")
        return f"TO_TIMESTAMP({string(value)},'{MASK}')"
    if kind in ("DATE", "TIME"):
        mask = "YYYY-MM-DD" if kind == "DATE" else "HH24:MI:SS"
        return f"TO_{kind}({string(value)},'{mask}')"
    return string(value)


def string(value: str | None) -> str:
    """Render text in bounded chunks without splitting a surrogate pair."""
    if value is None:
        return "NULL"
    if not value:
        return "N''"
    chunks = [f"BINTOSTR(X'{cesu8(value[i:i+700]).hex()}')" for i in range(0, len(value), 700)]
    if len(chunks) > 1:
        chunks[0] = f"TO_NCLOB({chunks[0]})"
    return " || ".join(chunks)


def canonical(value: str | None, col: dict) -> str | None:
    """Compare full precision values independently of presentation differences."""
    if value is None:
        return None
    kind = col["type"]
    if kind.startswith("DECIMAL"):
        return edm.Decimal.to_sql_key(Decimal(value))
    if kind in ("REAL", "DOUBLE"):
        return str(edm.PRIMITIVES[col["primitive"]].to_sql(value))
    if "offset_column" in col:
        suffix = zone(value)
        return edm.DateTime.to_sql_key(value[: -len(suffix)]) + suffix
    if kind == "TIMESTAMP":
        return edm.DateTime.to_sql_key(value)
    if kind == "TIME":
        return edm.TimeOfDay.to_sql_key(value)
    return value
