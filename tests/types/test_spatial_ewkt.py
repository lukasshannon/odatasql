"""Compare the EWKT codec and stock SQLite on inserts and updates."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.edm import Geography, Geometry, GeometryLineString, SpatialText
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(properties: str, types: str = "") -> str:
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Map">
      {types}<EntityType Name="Site" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
      </Schema></DataServices></Edmx>""")
    return compile_model(model, model.relationships())[0]


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
@pytest.mark.parametrize(
    ("descriptor", "srid", "valid", "invalid"),
    [
        (
            GeometryLineString,
            "variable",
            [
                "SRID=3857;LINESTRING(0 0,1 1)",
                "srid=000;LineString EMPTY",
                "SRID=999999999999999999999; \tlinestringm(1 2 4,2 3 1)\n",
                "SRID=1; LINESTRING \t ZM\r\n EMPTY ",
                "SRID=0;LineString Z (0 1 2,1 0 2)",
            ],
            [
                "SRID=1x;LINESTRING(0 0,1 1)",
                "SRID=;LINESTRING EMPTY",
                "SRID=-1;LINESTRING EMPTY",
                "SRID=１;LINESTRING EMPTY",
                "SRID=1;LINESTRINGWRONG(0 0,1 1)",
                "SRID=1;LINESTRINGEMPTY",
                "SRID=2;LINESTRING Z Z EMPTY",
                "SRID=1;LINESTRING MZ EMPTY",
                "SRID=1;LINESTRING",
                "SRID=1;LINESTRING EMPTY suffix",
                "SRID=1;LINESTRING(1 1,0 0",
                "SRID=1;POINT EMPTY",
                "SRID=1;LINESTRING(0 0;1 1)",
                "SRID=1;LINESTRING EMPTY\0",
                "SRID=1\0x;LINESTRING EMPTY",
                "SRID=1;LINE\u017fTRING EMPTY",
            ],
        ),
        (
            Geography,
            "+004326",
            [
                "SRID=4326;FULLGLOBE",
                "SrId=04326;fullglobe\t",
                "SRID=4326;GEOMETRYCOLLECTION(POINT(0 0))",
                "SRID=4326;POINTZM EMPTY",
                "SRID=4326;MULTIPOLYGON EMPTY",
            ],
            [
                "SRID=3857;POINT(0 0)",
                "SRID=4326;ARBITRARY(0 0)",
                "SRID=4326;FULLGLOBE(0 0)",
                "SRID=4326;FULLGLOBE EMPTY",
                "SRID=4326;FULLGLOBE\0x",
                "SRID=4326;POINTLESS(0 0)",
            ],
        ),
        (
            Geometry,
            "9223372036854775808",
            [
                "SRID=09223372036854775808;POINT(1 2)",
                "SRID=9223372036854775808;POLYGON EMPTY",
            ],
            [
                "SRID=9223372036854775809;POINT(1 2)",
                "SRID=9223372036854775808;FULLGLOBE",
                "SRID=9223372036854775808;GEOMETRYCOLLECTION EXTRA EMPTY",
            ],
        ),
    ],
)
def test_storage_preserves_valid_text_and_both_paths_reject_bad_headers(
    encoding: str, descriptor: type[SpatialText], srid: str, valid: list[str], invalid: list[str]
) -> None:
    sql = recipe(f'<Property Name="Shape" Type="{descriptor.edm_name}" SRID="{srid}"/>')
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(sql)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        for value in valid:
            assert descriptor.to_sql(value, facets={"SRID": srid}) == value
            db.execute("UPDATE Site SET Shape=?", (value,))
            assert db.execute("SELECT Shape FROM Site").fetchone() == (value,)
        for value in invalid:
            with pytest.raises(ValueError):
                descriptor.to_sql(value, facets={"SRID": srid})
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site SET Shape=?", (value,))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Site VALUES(2,?)", (value,))
        db.execute("UPDATE Site SET Shape=NULL")
        assert db.execute("SELECT Shape FROM Site").fetchone() == (None,)


def test_named_type_keeps_default_srid_on_complex_members_and_collection_items() -> None:
    types = """<TypeDefinition Name="Route" UnderlyingType="Edm.GeographyLineString"/>
      <ComplexType Name="Path"><Property Name="Route" Type="Map.Route" Nullable="false"/></ComplexType>"""
    sql = recipe(
        '<Property Name="Details" Type="Map.Path"/>'
        '<Property Name="History" Type="Collection(Map.Route)" Nullable="true"/>',
        types,
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        value = "SRID=004326;LINESTRING(0 0,1 1)"
        db.execute("INSERT INTO Site(Id,Details__present,Details__Route) VALUES(1,1,?)", (value,))
        db.execute("INSERT INTO Site__History VALUES(1,0,?)", (value,))
        for bad in ("SRID=0;LINESTRING EMPTY", "SRID=4326;LINESTRINGMAYBE EMPTY"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site SET Details__Route=?", (bad,))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site__History SET value=?", (bad,))
        assert db.execute("SELECT value FROM Site__History").fetchone() == (value,)


def test_ewkt_read_preserves_spelling_and_checks_a_supplied_srid() -> None:
    text = "srid=0003857;LineString M(0 0 1,1 1 2)"
    assert GeometryLineString.from_sql(text) == text
    assert GeometryLineString.from_sql(text, facets={"SRID": "3857"}) == text
    with pytest.raises(ValueError, match="disagrees with declared SRID"):
        GeometryLineString.from_sql(text, facets={})
