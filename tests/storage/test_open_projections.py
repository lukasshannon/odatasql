"""Generate typed SQL storage for explicitly selected properties observed in open entity payloads."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

XML = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop">
    <EntityType Name="Product" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Rank" Type="Edm.String"/>
      <NavigationProperty Name="Related" Type="Collection(Shop.Other)"/></EntityType>
    <EntityType Name="Special" BaseType="Shop.Product" OpenType="true"><Property Name="Code" Type="Edm.String"/></EntityType>
    <EntityType Name="Other"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
    <ComplexType Name="Detail"><Property Name="Label" Type="Edm.String" Nullable="false"/></ComplexType>
    <TypeDefinition Name="ShortLabel" UnderlyingType="Edm.String" MaxLength="2"/>
    <EntityContainer Name="Catalog"><EntitySet Name="First" EntityType="Shop.Product"/>
      <EntitySet Name="Second" EntityType="Shop.Product"/></EntityContainer>
  </Schema></DataServices></Edmx>"""

OWNER = "Shop.Product"


def compile_with(model: Model, specs: Iterable[tuple[str, str, str]]) -> tuple[str, MappingReport]:
    return compile_model(model, model.relationships(), open_properties=specs)


def test_projected_fields_roundtrip_without_changing_service_metadata() -> None:
    model = Model(XML)
    baseline = compile_with(model, [])
    specs = [
        (OWNER, name, typ)
        for name, typ in [
            ("rank", "Edm.Byte"),
            ("Info", "Shop.Detail"),
            ("Entries", "Collection(Shop.Detail)"),
            ("Price", "Edm.Decimal"),
            ("Label", "Shop.ShortLabel"),
            ("Clock", "Edm.TimeOfDay"),
        ]
    ]
    sql, report = compile_with(model, specs)
    assert compile_with(model, reversed(specs)) == (sql, report)
    assert compile_with(model, []) == baseline
    assert report["summary"]["declared_properties"] == baseline[1]["summary"]["declared_properties"]
    projections = report["projected_properties"][OWNER]
    assert projections["Price"]["facets"] == {"Scale": "variable"}
    assert projections["Clock"]["facets"] == {"Precision": "12"}
    assert projections["Label"]["facets"] == {"MaxLength": "2"}
    assert projections["Label"]["underlying_type"] == "Edm.String"
    rank = projections["rank"]
    assert rank == {
        "type": "Edm.Byte",
        "table": "Product",
        "property_path": "@dynamic/rank",
        "specified_column": "@specified/rank",
        "column": "rank__2",
    }
    assert report["entities"]["Shop.Special"]["write_tables"] == ["Product", "Special"]
    (entries,) = report["collections"]
    assert entries["property"] == projections["Entries"]["property_path"]
    assert entries["owner_columns"] == ["owner__@set", "owner__Id"]
    first, second = "Shop.Catalog/First", "Shop.Catalog/Second"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            'INSERT INTO Product(Id,"@set", Rank) VALUES(1,?,?)', [(first, "A"), (second, "B")]
        )
        db.execute('INSERT INTO Special(Id,"@set") VALUES(1,?)', (first,))
        db.execute('UPDATE Product SET "@specified/rank"=1 WHERE "@set"=?', (first,))
        assert db.execute(
            'SELECT "@specified/rank", rank__2 FROM Product ORDER BY "@set"'
        ).fetchall() == [(1, None), (0, None)]
        db.execute(
            'UPDATE Product SET rank__2=255, "@specified/Price"=1, Price=?, '
            '"@specified/Clock"=1, Clock=? WHERE "@set"=?',
            ("3.000100", "12:01:01.123456789012", first),
        )
        assert db.execute(
            'SELECT Rank, rank__2, Price, Clock FROM Product WHERE "@set"=?', (first,)
        ).fetchone() == ("A", 255, "3.000100", "12:01:01.123456789012")
        for statement in (
            "UPDATE Product SET rank__2=256",
            'UPDATE Product SET "@specified/rank"=0',
            "UPDATE Product SET \"@specified/Label\"=1, Label='long'",
            "UPDATE Product SET Info__present=1, Info__Label='x'",
            'UPDATE Product SET "@specified/Info"=1, Info__present=1',
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        db.execute(
            "UPDATE Product SET \"@specified/Info\"=1, Info__present=1, Info__Label='x', "
            '"@specified/Entries"=1 WHERE "@set"=?',
            (first,),
        )
        insert = 'INSERT INTO Product__Entries("owner__@set",owner__Id,ordinal,value__present,value__Label) VALUES(?,1,0,1,?)'
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (second, "wrong owner"))
        db.execute(insert, (first, "typed"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE Product SET "@specified/Entries"=0 WHERE "@set"=?', (first,))
        db.execute("DELETE FROM Product__Entries")
        assert db.execute(
            'SELECT "@specified/Entries" FROM Product ORDER BY "@set"'
        ).fetchall() == [(1,), (0,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("specs", "error"),
    [
        ([("Shop.Other", "Notes", "Edm.String")], "open entity type"),
        ([("Missing.Type", "Notes", "Edm.String")], "open entity type"),
        ([(OWNER, "Invalid/Path", "Edm.String")], "simple identifier"),
        ([(OWNER, "Extra", "Shop.Product")], "unsupported projection type"),
        ([(OWNER, "Extra", "Collection(Edm.Unknown)")], "unsupported projection type"),
        ([(OWNER, "Related", "Edm.String")], "declared member"),
        ([(OWNER, "Code", "Edm.String")], "declared member"),
        ([("Shop.Special", "Rank", "Edm.String")], "declared member"),
        ([(OWNER, "X", "Edm.String"), (OWNER, "X", "Edm.String")], "duplicate projection"),
        ([(OWNER, "X", "Edm.Byte"), ("Shop.Special", "X", "Edm.String")], "inherited projection"),
    ],
)
def test_reject_ambiguous_or_unusable_storage(
    specs: Iterable[tuple[str, str, str]], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        compile_with(Model(XML), specs)


def test_subtype_spatial_coordinates_and_named_enum_collection() -> None:
    xml = XML.replace(
        "<EntityContainer",
        '<EnumType Name="Status"><Member Name="Ready" Value="3"/></EnumType><EntityContainer',
    )
    sql, report = compile_with(
        Model(xml),
        [
            ("Shop.Special", "Spot", "Edm.GeometryPoint"),
            ("Shop.Special", "States", "Collection(Shop.Status)"),
        ],
    )
    (spot,) = (p for p in report["structured_properties"] if p["property"] == "@dynamic/Spot")
    (states,) = report["collections"]
    assert (spot["owner_table"], spot["srid"]) == ("Special", "variable")
    assert states["item_type"] == "Shop.Status"
    assert (
        report["projected_properties"]["Shop.Special"]["States"]["underlying_type"] == "Edm.Int32"
    )
    assert {"table": states["collection_table"], "column": "value"} in report["enumerations"][
        "Shop.Status"
    ]["columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        first = "Shop.Catalog/First"
        db.execute('INSERT INTO Product(Id,"@set") VALUES(1,?)', (first,))
        db.execute(
            'INSERT INTO Special(Id,"@set","@specified/Spot",Spot__present,Spot__X,Spot__Y,Spot__SRID,'
            '"@specified/States") VALUES(1,?,1,1,12,21,3857,1)',
            (first,),
        )
        db.execute(
            'INSERT INTO Special__States("owner__@set",owner__Id,ordinal,value) VALUES(?,1,0,3)',
            (first,),
        )
        assert db.execute("SELECT Spot__SRID FROM Special").fetchone() == (3857,)
        db.execute("DELETE FROM Special WHERE Id=1")
        assert db.execute("SELECT COUNT(*) FROM Special__States").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM Product").fetchone() == (1,)


def test_cli_records_options_and_preserves_recipe_on_invalid_projection(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    metadata = tmp_path / "model.xml"
    metadata.write_text(XML)
    out = tmp_path / "recipe"
    command = [
        sys.executable,
        "-m",
        "odatasql.sqlite",
        str(metadata),
        "--out",
        str(out),
        "--open-property",
        OWNER,
        "Count",
        "Edm.Int16",
        "--open-property",
        OWNER,
        "Tags",
        "Collection(Edm.String)",
    ]
    subprocess.run(command, cwd=root, check=True, capture_output=True, timeout=20)
    sql = (out / "schema.sql").read_bytes()
    mapping = (out / "mapping.json").read_bytes()
    assert set(json.loads(mapping)["projected_properties"][OWNER]) == {"Count", "Tags"}
    failure = subprocess.run(
        [*command, "--open-property", OWNER, "Code", "Edm.Int32"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert failure.returncode and "declared member" in failure.stderr
    assert (out / "schema.sql").read_bytes() == sql and (
        out / "mapping.json"
    ).read_bytes() == mapping
