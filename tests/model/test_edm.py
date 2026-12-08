"""Exercise every primitive descriptor through the compiler, a SQLite bind, and a read."""

import math
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from typing import get_type_hints

import pytest

from odatasql import csdl, edm
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(name: str, facets: str = "") -> str:
    """Compile a single-property model so the test can exercise its SQLite representation."""
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Example">
      <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="Value" Type="{name}" Nullable="false" {facets}/>
      </EntityType></Schema></DataServices></Edmx>""")
    return compile_model(model, [])[0]


SAMPLES = {
    "Binary": b"\x00\xff",
    "Stream": b"abc\x00",
    "Boolean": True,
    "Byte": 255,
    "SByte": -128,
    "Int16": -32768,
    "Int32": 2147483647,
    "Int64": -(2**63),
    "Decimal": Decimal("9999999999999999999999999999.000000000001"),
    "Single": 1.25,
    "Double": math.nextafter(1, 2),
    "String": "a\x00β🍎",
    "Guid": uuid.UUID("01234567-89ab-cdef-0123-456789abcdef"),
    "Date": "-0001-12-31",
    "DateTime": "0000-02-29T00:00:00",
    "DateTimeOffset": "2020-02-29T12:30:45.123456789012-05:00",
    "Duration": "-P12DT1.123456789012S",
    "Time": "PT1H",
    "TimeOfDay": "23:59:59.999999999999",
}
SHAPES = {
    "": "POINT(1 2)",
    "LineString": "LINESTRING(1 2,3 4)",
    "Polygon": "POLYGON((0 0,0 1,1 1,0 0))",
    "Point": {"X": 1.25, "Y": 2.5, "Z": 3.0, "M": 4.0},
    "MultiPoint": "MULTIPOINT((1 2),(3 4))",
    "MultiLineString": "MULTILINESTRING((1 2,3 4))",
    "MultiPolygon": "MULTIPOLYGON(((0 0,0 1,1 1,0 0)))",
    "Collection": "GEOMETRYCOLLECTION(POINT(1 2))",
}
for family, srid in (("Geography", 4326), ("Geometry", 0)):
    for suffix, value in SHAPES.items():
        SAMPLES[family + suffix] = value if suffix == "Point" else f"SRID={srid};{value}"


@pytest.mark.parametrize("codec", [edm.Byte, edm.SByte, edm.Int16, edm.Int32, edm.Int64])
def test_integer_readback_requires_an_integer_in_the_declared_range(
    codec: type[edm.Integer],
) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        text, real, blob = db.execute("SELECT '1', 1.0, x'31'").fetchone()
        for invalid in (text, real, blob, True):
            with pytest.raises(TypeError):
                codec.from_sql(invalid)
        for bound in (codec.minimum, codec.maximum):
            assert codec.from_sql(db.execute("SELECT ?", (bound,)).fetchone()[0]) == bound
        for invalid in (codec.minimum - 1, codec.maximum + 1):
            with pytest.raises(ValueError, match="range"):
                codec.from_sql(invalid)


@pytest.mark.parametrize("text", ["a\ud800", "a\udfff", "a\ud83c\udf4e"])
def test_string_codec_rejects_surrogate_code_points_before_binding(text: str) -> None:
    """Python's SQLite driver requires each string to encode as scalar UTF-8 text."""
    with pytest.raises(ValueError, match=r"Edm\.String: unpaired Unicode surrogate at character 1"):
        edm.String.to_sql(text)


def test_string_readback_requires_sqlite_text() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        text, integer, real, blob = db.execute("SELECT ?, 1, 1.5, x'61'", ("a\0β",)).fetchone()
    assert edm.String.from_sql(text) == "a\0β"
    for invalid in (integer, real, blob):
        with pytest.raises(TypeError):
            edm.String.from_sql(invalid)


@pytest.mark.parametrize(
    ("codec", "valid", "invalid"),
    [
        (edm.Date, "2000-02-29", "1900-02-29"),
        (edm.TimeOfDay, "23:59:59.000000000001", "24:00"),
        (edm.DateTime, "2000-02-29T12:00", "2000-02-30T12:00"),
        (edm.DateTimeOffset, "2000-02-29T12:00:00.0100+05:30", "2000-02-29T12:00+14:01"),
        (edm.Duration, "-P2DT3.0100S", "P3H"),
        (edm.Time, "PT03H", "PT"),
    ],
)
def test_temporal_readback_validates_without_normalizing(
    codec: type[edm.Temporal], valid: str, invalid: str
) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        original, malformed, integer = db.execute("SELECT ?, ?, 1", (valid, invalid)).fetchone()
    assert codec.from_sql(original) == valid
    with pytest.raises(ValueError):
        codec.from_sql(malformed)
    with pytest.raises(TypeError):
        codec.from_sql(integer)


def test_guid_literal_and_uuid_bindings_share_canonical_storage() -> None:
    guid = uuid.UUID("01234567-89ab-cdef-0123-456789abcdef")
    assert edm.Guid.from_literal(str(guid).upper()) == guid
    assert edm.Guid.to_sql(guid.hex) == edm.Guid.to_sql(guid) == str(guid)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Edm.Guid", f'DefaultValue="{str(guid).upper()}"'))
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        assert db.execute("SELECT Value FROM Item").fetchone() == (str(guid),)


@pytest.mark.parametrize(
    "value",
    [
        "0123456789abcdef0123456789abcdef",
        "{01234567-89ab-cdef-0123-456789abcdef}",
        "urn:uuid:01234567-89ab-cdef-0123-456789abcdef",
        "0-123456789ab-cdef-0123-456789abcdef",
        "０1234567-89ab-cdef-0123-456789abcdef",
        "01234567-89ab-cdef-0123-456789abcdeg",
    ],
)
def test_v4_guid_defaults_must_be_odata_literals(value: str) -> None:
    with pytest.raises(ValueError, match="Value: invalid Edm.Guid DefaultValue"):
        recipe("Edm.Guid", f'DefaultValue="{value}"')


def test_every_descriptor_has_a_roundtrip_case() -> None:
    assert set(edm.PRIMITIVES) == {"Edm." + name for name in SAMPLES}


@pytest.mark.parametrize("name", SAMPLES)
def test_primitive_roundtrip(name: str) -> None:
    descriptor = edm.PRIMITIVES["Edm." + name]
    value = SAMPLES[name]
    with closing(sqlite3.connect(":memory:")) as db:
        facets = {
            edm.Decimal: 'Scale="variable"',
            edm.Duration: 'Precision="12"',
            edm.DateTimeOffset: 'Precision="12"',
            edm.TimeOfDay: 'Precision="12"',
        }.get(descriptor, "")
        db.executescript(recipe(descriptor.edm_name, facets))
        encoded = descriptor.to_sql(value)
        if isinstance(encoded, dict):
            axes = list(encoded)
            columns = ", ".join("Value__" + axis for axis in axes)
            params = ", ".join("?" for _ in axes)
            db.execute(
                f"INSERT INTO Item (Id,{columns}) VALUES (1,{params})", tuple(encoded.values())
            )
            raw = dict(zip(axes, db.execute(f"SELECT {columns} FROM Item").fetchone(), strict=True))
        else:
            db.execute("INSERT INTO Item VALUES (1,?)", (encoded,))
            (raw,) = db.execute("SELECT Value FROM Item").fetchone()
            assert db.execute("PRAGMA table_info(Item)").fetchall()[1][2] == descriptor.sql_type
        assert descriptor.from_sql(raw) == value


@pytest.mark.parametrize("descriptor", [edm.Single, edm.Double])
def test_ieee_special_values_are_distinct_from_sql_null(descriptor: type[edm.Floating]) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe(descriptor.edm_name))
        for key, value in enumerate([float("nan"), float("inf"), -float("inf"), -0.0, 0.0]):
            db.execute("INSERT INTO Item VALUES (?,?)", (key, descriptor.to_sql(value)))
        raw = [row[0] for row in db.execute("SELECT Value FROM Item ORDER BY Id")]
        assert raw == ["NaN", "INF", "-INF", "-0", 0.0]
        assert math.isnan(descriptor.from_sql(raw[0]))
        assert math.copysign(1, descriptor.from_sql(raw[3])) == -1
    assert edm.Single.to_sql(16777217.0) == 16777216.0


@pytest.mark.parametrize("descriptor", [edm.Single, edm.Double])
def test_float_binding_distinguishes_overflow_from_explicit_infinity(
    descriptor: type[edm.Floating],
) -> None:
    for value in ("1e9999", "-1e9999"):
        with pytest.raises(OverflowError, match=descriptor.edm_name):
            descriptor.to_sql(value)
        with pytest.raises(ValueError, match=descriptor.edm_name):
            descriptor.from_literal(value)
    assert descriptor.to_sql(" +Infinity ") == "INF"
    assert descriptor.to_sql("-INF") == "-INF"
    for invalid in (True, b"2.5"):
        with pytest.raises(TypeError, match=descriptor.edm_name):
            descriptor.to_sql(invalid)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("facets", "valid", "invalid"),
    [
        ("", "900719925474099312345", "0.25"),
        ('Precision="3"', "999", "99.9"),
        ('Precision="3" Scale="VaRiAbLe"', "0.123", "0.1234"),
        ('Scale="Floating"', "INF", "1.x"),
    ],
)
def test_decimal_facets_constrain_sql_writes(facets: str, valid: str, invalid: str) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Edm.Decimal", facets))
        db.execute("INSERT INTO Item VALUES (1,?)", (valid,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Value=?", (invalid,))


@pytest.mark.parametrize(
    "facets", ['Scale="typo"', 'Precision="0"', 'Precision="many"', 'Precision="2" Scale="3"']
)
def test_invalid_decimal_facets_fail_compilation(facets: str) -> None:
    with pytest.raises(ValueError, match="Scale|Precision"):
        recipe("Edm.Decimal", facets)


@pytest.mark.parametrize(
    ("precision", "emax", "etiny"), [(7, 96, -101), (16, 384, -398), (34, 6144, -6176)]
)
def test_floating_decimal_sql_enforces_significand_and_exponent(
    precision: int, emax: int, etiny: int
) -> None:
    facets = f'Precision="{precision}" Scale="floating"'
    maximum = "9." + "9" * (precision - 1) + f"E+{emax}"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Edm.Decimal", facets))
        for value in [
            maximum,
            "-" + maximum,
            f"1E{etiny}",
            f"-1E{etiny}",
            "-1234.5670000",
            "0",
            "INF",
            "-INF",
            "NaN",
        ]:
            encoded = edm.Decimal.to_sql(value)
            db.execute("INSERT INTO Item VALUES (1,?)", (encoded,))
            assert db.execute("SELECT Value FROM Item").fetchone() == (encoded,)
            db.execute("DELETE FROM Item")
        for value in [
            f"1E+{emax + 1}",
            f"-1E{etiny - 1}",
            f"1.1E{etiny}",
            "1." + "0" * (precision - 1) + "1",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Item VALUES (1,?)", (edm.Decimal.to_sql(value),))


def test_nonstandard_floating_precision_limits_significant_digits() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Edm.Decimal", 'Precision="3" Scale="floating"'))
        db.execute("INSERT INTO Item VALUES (1,'00012.30000'), (2,'10000000')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Item VALUES (3,'0.0000001002')")


def test_floating_decimal_and_invalid_clock_values() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Edm.Decimal", 'Scale="floating"'))
        db.execute("INSERT INTO Item VALUES (1,?)", (edm.Decimal.to_sql(Decimal("NaN")),))
        assert edm.Decimal.from_sql(db.execute("SELECT Value FROM Item").fetchone()[0]).is_nan()
    for descriptor, value in [
        (edm.Date, "2023-02-29"),
        (edm.TimeOfDay, "24:00"),
        (edm.Duration, "P"),
    ]:
        with pytest.raises(ValueError):
            descriptor.to_sql(value)


def test_csdl_classes_share_the_compiler_descriptors() -> None:
    prop = csdl.Property.from_pascal(Name="Sku", Type=edm.String)
    base = csdl.EntityType(csdl.SimpleIdentifier("Base"), [csdl.Key("Sku"), prop])
    derived = csdl.EntityType(csdl.SimpleIdentifier("Stock"), [], base_type=base)
    assert derived.key is not None and derived.key.name == "Sku"
    composite = csdl.EntityType(
        csdl.SimpleIdentifier("Bin"), [csdl.Key("Region"), csdl.Key("Site/Code", "Zone")]
    )
    assert composite.key is not None and composite.key.refs == (
        csdl.PropertyRef("Region"),
        csdl.PropertyRef("Site/Code", "Zone"),
    )
    assert derived.properties[0].type is edm.PRIMITIVES["Edm.String"]
    assert edm.Guid.parse("unparseable") is None


@pytest.mark.parametrize(
    ("declaration", "field", "expected"),
    [
        (csdl.ComplexType, "contents", list[csdl.Property | csdl.Annotation]),
        (csdl.EnumType, "contents", list[csdl.Member | csdl.Annotation]),
        (
            csdl.EntityType,
            "contents",
            list[csdl.Key | csdl.Property | csdl.NavigationProperty | csdl.Annotation],
        ),
        (
            csdl.Property,
            "type",
            type[edm.PrimitiveType | csdl.ComplexType | csdl.EnumType] | csdl.Collection,
        ),
        (csdl.NavigationProperty, "type", type[csdl.EntityType] | csdl.Collection),
    ],
)
def test_csdl_declaration_types_are_inspectable(
    declaration: type, field: str, expected: object
) -> None:
    assert get_type_hints(declaration)[field] == expected


def test_csdl_constructors_preserve_subclasses_slots_and_caller_defined_models() -> None:
    class Label(csdl.Property):
        __slots__ = ()

    label = Label.from_pascal(Name="Label", Type=edm.String)
    assert type(label) is Label and not hasattr(label, "__dict__")
    assert Label.batch([("Label", edm.String), ("Code", {"type": edm.Int32})]) == [
        label,
        Label.from_pascal(Name="Code", Type=edm.Int32),
    ]

    @csdl.allows_pascal
    @csdl.allows_batch
    @dataclass
    class Facet:
        max_length: int

    # Callers can also opt into the constructors without inheriting a CSDL class.
    assert getattr(Facet, "from_pascal")(MaxLength=5) == Facet(5)
    assert getattr(Facet, "batch")([(3,), ({"max_length": 7},)]) == [Facet(3), Facet(7)]


def test_csdl_child_properties_follow_changes_in_document_order() -> None:
    code = csdl.Property.from_pascal(Name="Code", Type=edm.String)
    label = csdl.Property.from_pascal(Name="Label", Type=edm.String)
    annotation = csdl.Annotation(csdl.SimpleIdentifier("Display"))
    value = csdl.ComplexType(csdl.SimpleIdentifier("Labelled"), [code, annotation])
    first_read = value.properties
    value.contents.append(label)
    assert value.properties == [code, label]
    assert first_read == [code]
    assert value.annotations == [annotation]
