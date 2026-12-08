"""Verify typed projections at each physical use of an open complex type."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

DOCUMENT = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Docs" Alias="D">
    <EntityType Name="Entry" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="Block" Type="D.Wrapper"/>
      <Property Name="Details" Type="Collection(D.Detail)" Nullable="true"/>
      <Property Name="Block__Detail__Level" Type="Edm.String"/></EntityType>
    <ComplexType Name="Wrapper"><Property Name="Detail" Type="D.Detail" Nullable="false"/></ComplexType>
    <ComplexType Name="Value" OpenType="true"/>
    <ComplexType Name="Detail" OpenType="true" BaseType="D.Value">
      <Property Name="Label" Type="Edm.String"/></ComplexType>
    <ComplexType Name="Node" OpenType="true"><Property Name="Children" Type="Collection(D.Node)" Nullable="true"/>
    </ComplexType>
  </Schema></DataServices></Edmx>"""


def recipe(*specs: tuple[str, str, str]) -> tuple[str, MappingReport]:
    model = Model(DOCUMENT)
    return compile_model(model, model.relationships(), open_properties=specs)


def test_inherited_dynamic_fields_on_optional_parents_and_nullable_collection_items() -> None:
    specs = [("Docs.Value", "Level", "Edm.Byte"), ("Docs.Detail", "Codes", "Collection(Edm.Int32)")]
    sql, report = recipe(*specs)
    assert recipe(*reversed(specs)) == (sql, report)
    levels = report["projected_properties"]["Docs.Value"]["Level"]
    assert levels["type"] == "Edm.Byte"
    inline, item = levels["locations"]
    assert (inline["owner_path"], inline["column"], inline["specified_column"]) == (
        "Block/Detail",
        "Block__Detail__Level__2",
        "@specified/Block/Detail/Level",
    )
    assert (item["table"], item["owner_path"], item["column"]) == (
        "Entry__Details",
        "value",
        "value__Level",
    )
    codes = report["projected_properties"]["Docs.Detail"]["Codes"]["locations"]
    (item_codes,) = (c for c in report["collections"] if c["property"] == codes[1]["property_path"])
    assert item_codes["owner_columns"] == ["owner__owner__Id", "owner__ordinal"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Entry(Id) VALUES (1)")
        # Detail is required inside Block. Its marker must follow the nullable outer Block.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE Entry SET "@specified/Block/Detail/Level"=1')
        db.execute(
            'UPDATE Entry SET Block__present=1, "@specified/Block/Detail/Level"=1, '
            "Block__Detail__Level__2=255, Block__Detail__Level='separate'"
        )
        assert db.execute(
            "SELECT Block__Detail__Level, Block__Detail__Level__2 FROM Entry"
        ).fetchone() == ("separate", 255)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Entry SET Block__present=0")
        db.execute("INSERT INTO Entry__Details(owner__Id,ordinal) VALUES(1,0),(1,1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE Entry__Details SET "@specified/value/Level"=1')
        db.execute(
            'UPDATE Entry__Details SET value__present=1, "@specified/value/Level"=1, '
            '"@specified/value/Codes"=1 WHERE ordinal=1'
        )
        assert db.execute(
            'SELECT "@specified/value/Level",value__Level FROM Entry__Details ORDER BY ordinal'
        ).fetchall() == [(0, None), (1, None)]
        insert = "INSERT INTO Entry__Details__value__Codes(owner__owner__Id,owner__ordinal,ordinal,value) VALUES(1,?,0,9)"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (0,))
        db.execute(insert, (1,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE Entry__Details SET "@specified/value/Codes"=0 WHERE ordinal=1')
        db.execute("DELETE FROM Entry")
        assert db.execute("SELECT count(*) FROM Entry__Details__value__Codes").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_nested_projections_follow_entity_projections_and_declared_recursive_collection_rows() -> (
    None
):
    sql, report = recipe(
        ("Docs.Entry", "Branches", "Collection(Docs.Node)"),
        ("Docs.Node", "Info", "Docs.Detail"),
        ("Docs.Value", "Labels", "Collection(Edm.String)"),
    )
    branches = next(c for c in report["collections"] if c["property"] == "@dynamic/Branches")
    assert branches["recursion"]["members"] == {"Children": {"nullable_items": True}}
    (location,) = report["projected_properties"]["Docs.Node"]["Info"]["locations"]
    assert (location["table"], location["owner_path"]) == ("Entry__Branches", "value")
    (label_site,) = (
        site
        for site in report["projected_properties"]["Docs.Value"]["Labels"]["locations"]
        if site["table"] == "Entry__Branches"
    )
    assert label_site["owner_path"] == "value/@dynamic/Info"
    (label_table,) = (
        c for c in report["collections"] if c["property"] == label_site["property_path"]
    )
    assert label_table["owner_columns"] == ["owner__owner__Id", "owner__@node"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Entry(Id,"@specified/Branches") VALUES(2,1)')
        db.execute(
            'INSERT INTO Entry__Branches(owner__Id,ordinal,"@node",value__present) VALUES(2,0,1,1)'
        )
        db.execute(
            'INSERT INTO Entry__Branches(owner__Id,ordinal,"@node","@parent","@member",value__present,'
            '"@specified/value/Info",value__Info__present,"@specified/value/@dynamic/Info/Labels") '
            "VALUES(2,0,2,1,'Children',1,1,1,1)"
        )
        insert = (
            'INSERT INTO Entry__Branches__value__Info__Labels(owner__owner__Id,"owner__@node",ordinal,value) '
            "VALUES(2,?,0,'tag')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (1,))
        db.execute(insert, (2,))
        db.execute('DELETE FROM Entry__Branches WHERE "@node"=1')
        assert db.execute(
            "SELECT count(*) FROM Entry__Branches__value__Info__Labels"
        ).fetchone() == (0,)


def test_projections_inside_new_collection_tables_keep_separate_locations() -> None:
    sql, report = recipe(
        ("Docs.Detail", "Tree", "Collection(Docs.Node)"), ("Docs.Node", "Color", "Edm.String")
    )
    locations = report["projected_properties"]["Docs.Node"]["Color"]["locations"]
    assert {loc["table"] for loc in locations} == {
        "Entry__Block__Detail__Tree",
        "Entry__Details__value__Tree",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            'INSERT INTO Entry(Id,Block__present,"@specified/Block/Detail/Tree") VALUES(1,1,1)'
        )
        db.execute(
            'INSERT INTO Entry__Block__Detail__Tree(owner__Id,ordinal,"@node",value__present,'
            '"@specified/value/Color",value__Color) VALUES(1,0,1,1,1,?)',
            ("red",),
        )
        db.execute(
            'INSERT INTO Entry__Details(owner__Id,ordinal,value__present,"@specified/value/Tree") VALUES(1,0,1,1)'
        )
        db.execute(
            'INSERT INTO Entry__Details__value__Tree(owner__owner__Id,owner__ordinal,ordinal,"@node",value__present,'
            '"@specified/value/Color",value__Color) VALUES(1,0,0,1,1,1,?)',
            ("green",),
        )
        db.execute("DELETE FROM Entry__Details")
        assert db.execute("SELECT value__Color FROM Entry__Block__Detail__Tree").fetchall() == [
            ("red",)
        ]
        assert db.execute("SELECT value__Color FROM Entry__Details__value__Tree").fetchall() == []


@pytest.mark.parametrize("typ", ["Docs.Detail", "Collection(Docs.Detail)", "Docs.Wrapper"])
def test_reject_projection_cycles_through_inline_collection_or_declared_members(typ: str) -> None:
    with pytest.raises(ValueError, match="recursive open-property projection"):
        recipe(("Docs.Value", "Again", typ))


def test_projection_does_not_require_an_unrelated_external_base() -> None:
    xml = DOCUMENT.replace(
        "<DataServices>",
        '<Reference Uri="other.xml"><Include Namespace="External"/></Reference><DataServices>',
    )
    xml = xml.replace(
        "</Schema>",
        '<ComplexType Name="Unused" BaseType="External.Value" OpenType="true"/></Schema>',
    )
    model = Model(xml)
    _, report = compile_model(
        model, model.relationships(), open_properties=[("Docs.Detail", "Extra", "Edm.String")]
    )
    assert len(report["projected_properties"]["Docs.Detail"]["Extra"]["locations"]) == 2
    assert report["unresolved_includes"][0]["namespace"] == "External"


def test_unused_type_has_no_locations_and_conflicting_derived_declarations_are_rejected() -> None:
    _, report = recipe(("Docs.Node", "Extra", "Edm.Int32"))
    assert report["projected_properties"]["Docs.Node"]["Extra"] == {
        "type": "Edm.Int32",
        "locations": [],
    }
    with pytest.raises(ValueError, match="declared member"):
        recipe(("Docs.Value", "Label", "Edm.String"))
    with pytest.raises(ValueError, match="inherited projection"):
        recipe(("Docs.Value", "Score", "Edm.Byte"), ("Docs.Detail", "Score", "Edm.Int16"))
