"""Render named SQLite columns using the EDM primitive registry."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.csdl import EnumType
from odatasql.edm import (
    PRIMITIVES,
    Binary,
    Boolean,
    Date,
    DateTime,
    DateTimeOffset,
    Decimal,
    Duration,
    Floating,
    Guid,
    Integer,
    Point,
    PrimitiveType,
    SpatialText,
    Stream,
    String,
    Time,
    TimeOfDay,
)
from odatasql.schema.namespaces import MODERN, edm_children
from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.storage.description import describe_storage

if TYPE_CHECKING:
    from odatasql.sqlite.model import Model


CANONICAL_KEY_TYPES = (Date, DateTime, DateTimeOffset, Decimal, Duration, Time, TimeOfDay)


def q(name: str) -> str:
    """Quote one SQLite identifier, doubling embedded double quotes."""
    if not name or "\x00" in name:
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def names(fields: Iterable[str]) -> str:
    """Quote a sequence of physical columns in key or projection order."""
    return ", ".join(map(q, fields))


def text_literal(value: str) -> str:
    """Keep NUL and carriage returns intact across database encodings and script readers."""
    replacements = []
    for character, marker in (("\r", "<CR>"), ("\0", "<NUL>")):
        if character in value:
            while marker in value:
                marker = marker[:-1] + "_>"
            value = value.replace(character, marker)
            replacements.append((marker, ord(character)))
    expression = "'" + value.replace("'", "''") + "'"
    for marker, codepoint in replacements:
        expression = f"replace({expression}, '{marker}', char({codepoint}))"
    return f"({expression})" if replacements else expression


def literal(value: str | bytes | int | float) -> str:
    """Render an encoded scalar value as a SQLite literal."""
    if isinstance(value, bytes):
        return f"X'{value.hex()}'"
    if isinstance(value, str):
        return text_literal(value)
    if isinstance(value, (int, float)):
        return str(value)
    raise TypeError(f"Unsupported SQLite literal type: {type(value).__name__}")


@dataclass
class Column:
    """Physical scalar declaration assembled before rendering SQLite DDL."""

    name: str
    sql_type: str
    required: bool
    checks: list[str]
    notes: list[str]
    default: SQLiteValue
    ascii_only: bool
    key_codec: str | None
    facets: dict[str, str]
    storage: dict

    def definition(self, *, include_default: bool = True) -> str:
        """Render a column declaration with its nullability, checks, and optional default."""
        result = f"{q(self.name)} {self.sql_type}" + (" NOT NULL" if self.required else "")
        if include_default and self.default is not None:
            result += " DEFAULT " + literal(self.default)
        if self.checks:
            result += " CHECK (\n        " + " AND\n        ".join(self.checks) + "\n    )"
        return result


def ascii_triggers(table: str, column: str) -> Iterator[str]:
    """GLOB stops at NUL. Inspect fixed-size spans of the database encoding on these writes."""
    c = "NEW." + q(column)
    # In UTF-8 an ASCII character uses one byte below 0x80. In UTF-16 it
    # also needs a zero high byte. Match 32 code units at once, padding the
    # last span with zero bytes (ASCII NUL) for a fixed-size GLOB pattern.
    units = 32
    unit_pattern = "CASE hex(CAST('A' AS BLOB)) WHEN '41' THEN '[0-7]?' WHEN '4100' THEN '[0-7]?00' ELSE '00[0-7]?' END"
    pattern = f"replace(hex(zeroblob({units})), '00', {unit_pattern})"
    width = f"({units} * length(CAST('A' AS BLOB)))"
    blob = f"CAST({c} AS BLOB)"
    # Slice the original BLOB by byte offset. Padding only a bounded chunk
    # avoids recopying the entire value for every step.
    chunk = f"substr(CAST(substr({blob}, i, {width}) || zeroblob({width}) AS BLOB), 1, {width})"
    body = (
        f" WHEN instr({c}, char(0)) BEGIN\n"
        f"    SELECT RAISE(ABORT, {literal(table + '.' + column + ' requires ASCII')}) WHERE EXISTS (\n"
        f"        WITH RECURSIVE offsets(i) AS (SELECT 1 UNION ALL SELECT i+{width} FROM offsets\n"
        f"            WHERE i+{width} <= length({blob}))\n"
        f"        SELECT 1 FROM offsets WHERE hex({chunk}) NOT GLOB {pattern});\nEND;"
    )
    for action, event in (("insert", "INSERT"), ("update", "UPDATE OF " + q(column))):
        yield f"CREATE TRIGGER {q('@ascii/' + action + '/' + table + '/' + column)} BEFORE {event} ON {q(table)}" + body


def reference_property(prop: Element) -> Element:
    """Copy the key's value domain without inheriting the entity's creation default."""
    reference = copy(prop)
    reference.attrib = {
        k: v for k, v in prop.attrib.items() if k not in ("DefaultValue", "Nullable")
    }
    return reference


def property_type(
    model: Model, prop: Element
) -> tuple[type[PrimitiveType] | None, EnumType | None, dict[str, str]]:
    """Resolve a property's primitive storage domain and effective facets."""
    edm = prop.attrib["Type"]
    qualified = model.resolve(edm)
    if definition := model.type_definitions.get(qualified):
        primitive = definition.underlying_type
        facets = definition.property_facets(prop.get("Name", edm), qualified, prop.attrib)
        return None if primitive is PrimitiveType else primitive, None, facets
    if qualified in model.enums:
        enum = model.enums[qualified]
        return enum.underlying_type, enum, prop.attrib
    if edm in ("Edm.DateTime", "Edm.DateTimeOffset") and not prop.tag.startswith(
        "{" + MODERN + "edm}"
    ):
        # Preserve the supported fractional range for legacy properties without a facet.
        return PRIMITIVES[edm], None, {"Precision": "12", **prop.attrib}
    return PRIMITIVES.get(edm), None, prop.attrib


def default_value(
    model: Model,
    primitive: type[PrimitiveType] | None,
    enum: EnumType | None,
    facets: dict[str, str],
    prop: Element,
    key_value: bool,
) -> SQLiteValue:
    """Decode one scalar default, using canonical storage for keys and references."""
    if "DefaultValue" not in facets or primitive is Stream:
        return None
    text = facets["DefaultValue"]
    name = prop.get("Name", prop.attrib["Type"])
    if primitive is None:
        raise ValueError(f"{name}: unsupported property type {prop.attrib['Type']}")
    if issubclass(primitive, Point):
        raise ValueError(f"{name}: point requires named coordinate columns")

    modern = prop.tag.startswith("{" + MODERN + "edm}")
    try:
        if enum is not None:
            return enum.to_sql(text)
        if primitive is Binary:
            return Binary.from_base64url(text) if modern else Binary.from_legacy_default(text)
        if modern:
            version = model.default_versions[prop]
            if issubclass(primitive, SpatialText):
                return primitive.from_csdl_default(text, primitive.srid_facet(facets), version)
            if primitive is Guid:
                return Guid.to_sql(Guid.from_literal(text))
            if primitive is Boolean:
                return Boolean.to_sql(Boolean.from_literal(text, version=version))
            if issubclass(primitive, Integer):
                return primitive.from_literal(text, version=version)
            if issubclass(primitive, Floating):
                return primitive.to_sql(primitive.from_literal(text, version=version))
            if primitive is Decimal:
                number = Decimal.from_literal(text, version=version)
                return Decimal.to_sql_key(number) if key_value else Decimal.to_sql(number)
            if issubclass(primitive, (DateTimeOffset, Duration)):
                text = primitive.from_literal(text)
        if issubclass(primitive, (DateTime, Duration, Time, TimeOfDay)):
            primitive.validate_precision(text, facets, name)
        if key_value and issubclass(primitive, CANONICAL_KEY_TYPES):
            return primitive.to_sql_key(text)
        return primitive.to_sql(text)
    except (ValueError, ArithmeticError) as exc:
        type_name = model.resolve(prop.attrib["Type"]) if enum is not None else primitive.edm_name
        raise ValueError(f"{name}: invalid {type_name} DefaultValue: {exc}") from exc


def reference_default(model: Model, prop: Element) -> str | None:
    """Render a property default for a generated reference column."""
    value = default_value(model, *property_type(model, prop), prop, key_value=True)
    return literal(value) if value is not None else None


def column(
    model: Model, name: str, prop: Element, required: bool, *, key_value: bool = False
) -> Column:
    """Construct a scalar SQLite column from an EDM property and its storage context."""
    c = q(name)
    primitive, enum, facets = property_type(model, prop)
    if primitive is None:
        raise ValueError(f"{name}: unsupported property type {prop.attrib['Type']}")
    if issubclass(primitive, Point):
        raise ValueError(f"{name}: point requires named coordinate columns")
    sql = primitive.sql_type
    if (
        primitive is Decimal
        and "Scale" not in facets
        and prop.tag.startswith("{" + MODERN + "edm}")
    ):
        facets = {**facets, "Scale": "0"}
    annotations = edm_children(prop, "Annotation")
    if issubclass(primitive, (String, Binary, Stream)):
        checks = primitive.checks(
            c, facets, annotations, legacy=not prop.tag.startswith("{" + MODERN + "edm}")
        )
    else:
        for facet in ("MaxLength", "Unicode"):
            if facet in facets:
                raise ValueError(f"{name}: {facet} is not applicable to {prop.attrib['Type']}")
        checks = primitive.checks(c, facets, annotations)
    notes = list(primitive.notes)
    if primitive is Binary:
        if prop.tag.startswith("{" + MODERN + "edm}"):
            notes.append(
                "Decode v4 JSON binary strings with Binary.from_base64url() before binding the BLOB."
            )
        else:
            notes.append(
                "Decode verbose JSON binary strings with Binary.from_base64() before binding the BLOB."
            )
    key_codec = None
    if key_value and issubclass(primitive, CANONICAL_KEY_TYPES):
        key_codec = f"odatasql.edm.{primitive.__name__}.to_sql_key"
        checks.extend(primitive.key_checks(c))
        notes.append(f"Bind keys and references with {primitive.__name__}.to_sql_key().")
    default = default_value(model, primitive, enum, facets, prop, key_value)
    if "DefaultValue" in facets and primitive is Stream:
        notes.append("Stream default remains in the CSDL metadata.")
    return Column(
        name,
        sql,
        required,
        checks,
        notes,
        default,
        facets.get("Unicode") in ("false", "0"),
        key_codec,
        facets,
        describe_storage(
            primitive,
            facets,
            key_codec,
            modern=prop.tag.startswith("{" + MODERN + "edm}"),
            enumeration=enum is not None,
            annotations=annotations,
        ),
    )
