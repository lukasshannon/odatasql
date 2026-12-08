"""Read numeric CSDL defaults through the compiler and exercise the generated SQLite recipe."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.edm import Boolean
from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

NS = "http://docs.oasis-open.org/odata/ns/"


def document(schema: str, version: str, references: str = "") -> str:
    return f"""<edmx:Edmx xmlns:edmx="{NS}edmx" xmlns="{NS}edm" Version="{version}">
        {references}<edmx:DataServices>{schema}</edmx:DataServices></edmx:Edmx>"""


def recipe(kind: str, text: str, *, version: str = "4.01", facets: str = "") -> str:
    schema = f"""<Schema Namespace="Catalog">
        <TypeDefinition Name="Number" UnderlyingType="Edm.{kind}" {facets}/>
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Value" Type="Catalog.Number" DefaultValue="{text}"/>
        </EntityType></Schema>"""
    return compile_model(Model(document(schema, version)), [])[0]


@pytest.mark.parametrize(
    ("kind", "text", "stored"),
    [
        ("Boolean", "FaLsE", 0),
        ("Boolean", "TRUE", 1),
        ("Byte", "007", 7),
        ("SByte", "-128", -128),
        ("Int16", "+32767", 32767),
        ("Int32", "%2b0000000001", 1),
        ("Int64", "-9223372036854775808", -(2**63)),
        ("Single", "1.6777217e7", 16777216.0),
        ("Single", "-0.0E10", "-0"),
        ("Double", "5E-324", 5e-324),
        ("Double", "NaN", "NaN"),
        ("Single", "INF", "INF"),
        ("Double", "-INF", "-INF"),
    ],
)
def test_literals_in_both_v4_versions_insert_the_expected_value(
    kind: str, text: str, stored: SQLiteValue
) -> None:
    for version in ("4.0", "4.01"):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(recipe(kind, text, version=version))
            db.execute("INSERT INTO Item(Id) VALUES (1)")
            assert db.execute("SELECT Value FROM Item").fetchone() == (stored,)


@pytest.mark.parametrize(
    ("kind", "invalid"),
    [
        ("Boolean", ("0", "1", " true", "yes", "falſe")),
        ("Byte", ("-0", "+1", "0001", "256")),
        ("SByte", ("-129", "+0001", "1.0")),
        ("Int16", ("0_001", "000001", "32768")),
        ("Int32", ("１２", " 1", "12 ", "1e2", "00000000001")),
        ("Int64", ("9223372036854775808", "-00000000000000000000")),
        ("Decimal", ("1_000", ".5", "1.", "sNaN", "Infinity", "1E", "０.１")),
        ("Single", ("1e39", "inf", "1.", "+INF", " 2")),
        ("Double", ("1e400", "nan", "-NaN", "Infinity", "3_0E4", "2%2B3")),
    ],
)
def test_invalid_or_out_of_range_literals_name_the_property(
    kind: str, invalid: tuple[str, ...]
) -> None:
    for text in invalid:
        with pytest.raises(ValueError, match=rf"Value: invalid Edm\.{kind} DefaultValue"):
            recipe(kind, text)


@pytest.mark.parametrize(
    ("text", "facets", "stored"),
    [
        ("+001.2500e%2B2", 'Scale="variable"', "125.00"),
        ("1E-7", 'Scale="variable"', "0.0000001"),
        ("NaN", 'Scale="floating"', "NaN"),
        ("INF", 'Scale="floating"', "INF"),
        ("-INF", 'Scale="floating"', "-INF"),
    ],
)
def test_extended_decimal_syntax_only_applies_to_v401(text: str, facets: str, stored: str) -> None:
    with pytest.raises(ValueError, match="Value: invalid Edm.Decimal DefaultValue"):
        recipe("Decimal", text, version="4.0", facets='Scale="variable"')
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe("Decimal", text, facets=facets))
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        assert db.execute("SELECT Value FROM Item").fetchone() == (stored,)


@pytest.mark.parametrize(
    ("literal", "error"),
    [
        ("70000", "Outside Int16 range"),
        ("1_000", "integer text"),
        ("１２", "integer text"),
        ("&#160;1", "integer text"),
        (" +" + "0" * 5000 + "123 ", None),
        ("-32768", None),
    ],
)
def test_legacy_integer_default_checks_decimal_text_and_range(
    literal: str, error: str | None
) -> None:
    xml = f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
        <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Sales">
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Quantity" Type="Edm.Int16" DefaultValue="{literal}"/></EntityType>
        </Schema></DataServices></Edmx>"""
    if error:
        with pytest.raises(
            ValueError, match=rf"Quantity: invalid Edm\.Int16 DefaultValue: .*{error}"
        ):
            compile_model(Model(xml), [])
    else:
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(compile_model(Model(xml), [])[0])
            db.execute("INSERT INTO Item(Id) VALUES (1)")
            assert db.execute("SELECT Quantity FROM Item").fetchone() == (
                (-32768 if literal.startswith("-") else 123),
            )


def test_boolean_codec_rejects_values_outside_the_sqlite_boolean_domain() -> None:
    for value in (-1, 2):
        with pytest.raises(ValueError):
            Boolean.from_sql(value)
        with pytest.raises(ValueError):
            Boolean.to_sql(value)
    with pytest.raises(TypeError):
        Boolean.to_sql(1.0)  # type: ignore[arg-type]  # A float compares equal to integer one.
    assert Boolean.from_sql(0) is False
    assert Boolean.from_sql(1) is True


def test_legacy_boolean_default_keeps_its_numeric_spelling() -> None:
    xml = """<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
        <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Sales">
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Active" Type="Edm.Boolean" DefaultValue="1"/></EntityType>
        </Schema></DataServices></Edmx>"""
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(compile_model(Model(xml), [])[0])
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        assert db.execute("SELECT Active FROM Item").fetchone() == (1,)
    invalid = xml.replace('DefaultValue="1"', 'DefaultValue="yes"')
    with pytest.raises(ValueError, match="Active: invalid Edm.Boolean DefaultValue"):
        compile_model(Model(invalid), [])


@pytest.mark.parametrize(("entry_version", "type_version"), [("4.0", "4.01"), ("4.01", "4.0")])
def test_nullable_complex_member_default_uses_declaring_documents_version(
    entry_version: str, type_version: str
) -> None:
    schema = """<Schema Namespace="Service"><EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Price" Type="D.Price"/>
        </EntityType></Schema>"""
    includes = '<edmx:Reference Uri="domain.xml"><edmx:Include Namespace="Domain" Alias="D"/></edmx:Reference>'
    types = """<Schema Namespace="Domain"><ComplexType Name="Price">
        <Property Name="Amount" Type="Edm.Decimal" Scale="variable" DefaultValue="1.25e-2" Nullable="false"/>
        </ComplexType></Schema>"""
    model = Model(
        document(schema, entry_version, includes),
        references={"domain.xml": document(types, type_version)},
    )
    if type_version == "4.0":
        with pytest.raises(ValueError, match="Amount: invalid Edm.Decimal DefaultValue"):
            compile_model(model, [])
    else:
        _, report = compile_model(model, [])
        assert report["conditional_defaults"]["Item"]["Price__Amount"]["value"] == "0.0125"
