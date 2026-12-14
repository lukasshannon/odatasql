"""Compile equivalent CSDL 3.0 collection property spellings and exercise their SQLite constraints."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html

V3_EDM = "http://schemas.microsoft.com/ado/2009/11/edm"


def recipe(prop: str, *, types: str = "", namespace: str = V3_EDM) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0"><DataServices>
        <Schema xmlns="{namespace}" Namespace="Inventory" Alias="I" xmlns:ext="urn:example:extension">
        {types}<ComplexType Name="Bin"><Property Name="Code" Type="Edm.Int32" Nullable="false"/></ComplexType>
        <EntityType Name="Shipment"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{prop}</EntityType></Schema></DataServices></Edmx>"""
    )
    sql, mapping = compile_model(model, model.relationships())
    # Compare the interpreted recipe independently of the original collection syntax.
    mapping.pop("source")
    return sql, mapping


def spellings(item: str, facets: str) -> tuple[str, str]:
    return (
        f'<Property Name="Items" Type="Collection({item})" {facets}/>',
        f'<Property Name="Items" Type="Collection"><TypeRef Type="{item}" {facets}/></Property>',
    )


@pytest.mark.parametrize(
    ("item", "facets", "column", "valid", "invalid", "canonical_type"),
    [
        (
            "Edm.String",
            'Nullable="0" FixedLength="1" Unicode="0" MaxLength="2"',
            "value",
            "ab",
            ["a", "abc", "éa", None],
            "Edm.String",
        ),
        (
            "Edm.Decimal",
            'Precision="4" Scale="2" Nullable="false"',
            "value",
            "12.34",
            ["123.45", "0.001", None],
            "Edm.Decimal",
        ),
        ("I.Bin", 'Nullable="false"', "value__Code", 42, [None, "east"], "Inventory.Bin"),
    ],
)
def test_both_declarations_publish_equivalent_typed_tables(
    item: str,
    facets: str,
    column: str,
    valid: int | str,
    invalid: list[str | None],
    canonical_type: str,
) -> None:
    inline, nested = spellings(item, facets)
    sql, report = recipe(nested)
    assert (sql, report) == recipe(inline)
    (mapping,) = report["collections"]
    assert mapping["item_type"] == canonical_type
    assert mapping["nullable_items"] is False
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        path = "value/Code" if item == "I.Bin" else "value"
        assert set(mapping["item_properties"]) == {path}
        field = mapping["item_properties"][path]
        assert field["column"] == column
        assert field["type"] == ("Edm.Int32" if item == "I.Bin" else item)
        sql_type, required = db.execute(
            'SELECT type, "notnull" FROM pragma_table_xinfo(?) WHERE name=?',
            (mapping["collection_table"], column),
        ).fetchone()
        assert field["sqlite_type"] == sql_type and field["required"] is bool(required)
        if item == "Edm.String":
            assert field["facets"]["MaxLength"] == "2"
        elif item == "Edm.Decimal":
            assert (field["facets"]["Precision"], field["facets"]["Scale"]) == ("4", "2")
        db.execute("INSERT INTO Shipment VALUES (1)")
        put = f'INSERT INTO Shipment__Items(owner__Id, ordinal, "{column}") VALUES (1, ?, ?)'
        db.execute(put, (0, valid))
        for bad in invalid:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(put, (1, bad))
        assert db.execute(f'SELECT "{column}" FROM Shipment__Items').fetchall() == [(valid,)]
        db.execute("DELETE FROM Shipment")
        assert not db.execute("SELECT 1 FROM Shipment__Items").fetchall()


def test_nested_reference_inside_reused_complex_type_and_foreign_extension() -> None:
    types = """<ComplexType Name="Package"><Property Name="Labels" Type="Collection">
        <ext:TypeRef Type="Edm.Byte"/><TypeRef Type="Edm.String" Nullable="true" MaxLength="3"/>
        </Property></ComplexType>"""
    sql, report = recipe(
        '<Property Name="Left" Type="I.Package" Nullable="false"/>'
        '<Property Name="Right" Type="I.Package" Nullable="false"/>',
        types=types,
    )
    assert [m["property"] for m in report["collections"]] == ["Left/Labels", "Right/Labels"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shipment VALUES (1)")
        for collection in report["collections"]:
            insert = f'INSERT INTO "{collection["collection_table"]}"(owner__Id,ordinal,value) VALUES (1,?,?)'
            db.execute(insert, (1, None))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (2, "long"))


@pytest.mark.parametrize(
    ("prop_type", "children", "error"),
    [
        ("Collection", "", "exactly one"),
        ("Collection", '<ext:TypeRef Type="Edm.Byte"/>', "exactly one"),
        ("Collection", '<TypeRef Type="Edm.Byte"/><TypeRef Type="Edm.String"/>', "exactly one"),
        ("Collection", "<TypeRef/>", "named item type"),
        ("Collection", '<TypeRef Type="Collection(Edm.Byte)"/>', "named item type"),
        ("Collection", '<TypeRef Type="Edm.String" DefaultValue="bad"/>', "DefaultValue"),
        ("Collection", '<TypeRef Type="Edm.String" Nullable="sure"/>', "Nullable"),
        ("Edm.Byte", '<TypeRef Type="Edm.String"/>', "TypeRef"),
        ("Collection(Edm.Byte)", '<TypeRef Type="Edm.String"/>', "TypeRef"),
    ],
)
def test_reject_ambiguous_or_invalid_item_declarations(
    prop_type: str, children: str, error: str
) -> None:
    with pytest.raises(ValueError, match=f"Inventory.Shipment/Items: .*{error}"):
        recipe(f'<Property Name="Items" Type="{prop_type}">{children}</Property>')


def test_conflicting_item_facets_report_the_property() -> None:
    with pytest.raises(ValueError, match="Inventory.Shipment/Items: .*MaxLength"):
        recipe(
            '<Property Name="Items" Type="Collection" MaxLength="3"><TypeRef Type="Edm.String" MaxLength="2"/></Property>'
        )


def test_equivalent_facets_on_both_nodes_use_xml_schema_boolean_values() -> None:
    prop = """<Property Name="Items" Type="Collection" Nullable="0" MaxLength="3">
        <TypeRef Type="Edm.String" Nullable="false" MaxLength="3" ext:Name="unrelated"/></Property>"""
    assert recipe(prop) == recipe(spellings("Edm.String", 'Nullable="false" MaxLength="3"')[0])


def test_service_collation_is_available_to_consumers_of_the_recipe() -> None:
    inline, nested = spellings("Edm.String", 'Collation="CatalogOrder"')
    sql, report = recipe(nested)
    assert (sql, report) == recipe(inline)
    assert report["collections"][0]["source_collation"] == "CatalogOrder"
    assert report["application_collations"] == [
        {
            "table": "Shipment__Items",
            "column": "value",
            "source_collation": "CatalogOrder",
            "sqlite_collation": "BINARY",
        }
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shipment VALUES (1)")
        db.execute("INSERT INTO Shipment__Items VALUES (1, 0, 'ab'), (1, 1, 'AB')")
        assert db.execute("SELECT count(DISTINCT value) FROM Shipment__Items").fetchone() == (2,)


def test_collation_diagnostic_follows_each_physical_string_column() -> None:
    types = '<ComplexType Name="Label"><Property Name="Text" Type="Edm.String" Collation="Catalog&amp;Order"/></ComplexType>'
    sql, report = recipe(
        '<Property Name="Title" Type="Edm.String" Collation="TitleOrder"/>'
        '<Property Name="Label" Type="I.Label"/>'
        '<Property Name="Labels" Type="Collection(I.Label)"/>',
        types=types,
    )
    assert {
        (entry["table"], entry["column"], entry["source_collation"])
        for entry in report["application_collations"]
    } == {
        ("Shipment", "Title", "TitleOrder"),
        ("Shipment", "Label__Text", "Catalog&Order"),
        ("Shipment__Labels", "value__Text", "Catalog&Order"),
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, None, report)
        assert html.count("SQLite compares using BINARY.") == 3
        assert html.count("service collation Catalog&amp;Order.") == 2


def test_pre_v3_metadata_cannot_use_nested_type_references() -> None:
    with pytest.raises(ValueError, match="Inventory.Shipment/Items: .*CSDL 3.0"):
        recipe(
            spellings("Edm.Byte", "")[1], namespace="http://schemas.microsoft.com/ado/2008/09/edm"
        )


def test_variable_spatial_reference_on_legacy_points_and_collection_items() -> None:
    point = '<Property Name="Location" Type="Edm.GeographyPoint" SRID="Variable" Nullable="false"/>'
    inline, nested = spellings("Edm.GeometryPoint", 'SRID="Variable" Nullable="false"')
    sql, mapping = recipe(point + inline)
    assert recipe(point + nested) == (sql, mapping)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            "INSERT INTO Shipment (Id, Location__X, Location__Y, Location__SRID) VALUES (1,0,0,4326)"
        )
        put = "INSERT INTO Shipment__Items (owner__Id, ordinal, value__X, value__Y, value__SRID) VALUES (1,?,0,0,?)"
        db.executemany(put, [(0, 3857), (1, 0)])
        assert db.execute(
            "SELECT value__SRID FROM Shipment__Items ORDER BY ordinal"
        ).fetchall() == [(3857,), (0,)]
        for invalid in (None, -1):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(put, (2, invalid))


@pytest.mark.parametrize("namespace", ["2006/04", "2008/09", "2009/11"])
def test_legacy_scalar_boolean_facets_reach_sqlite(namespace: str) -> None:
    """Numeric XML booleans constrain scalar properties just like their word forms."""
    prop = '<Property Name="Code" Type="Edm.String" Nullable=" 0 " FixedLength=" 1 " Unicode=" 0 " MaxLength="2"/>'
    sql, _ = recipe(prop, namespace=f"http://schemas.microsoft.com/ado/{namespace}/edm")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shipment VALUES (1, 'AB')")
        for value in (None, "A", "ABC", "éA"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Shipment SET Code=?", (value,))
