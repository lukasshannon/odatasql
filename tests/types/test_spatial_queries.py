"""Planar queries against typed point columns and stored EWKT."""

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing

import pytest

from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.spatial import register_geometry_operations


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    pytest.importorskip("shapely", minversion="2.1")
    with closing(sqlite3.connect(":memory:")) as connection:
        register_geometry_operations(connection)
        yield connection


@pytest.fixture
def ddl() -> str:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Map">
      <EntityType Name="Site"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="Boundary" Type="Edm.GeometryPolygon"/>
      <Property Name="At" Type="Edm.GeometryPoint" SRID="variable"/>
      </EntityType></Schema></DataServices></Edmx>""")
    return compile_model(model, model.relationships())[0]


def test_plain_sqlite_and_missing_dependency(monkeypatch: pytest.MonkeyPatch, ddl: str) -> None:
    monkeypatch.setitem(sys.modules, "shapely", None)
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(ddl)
        connection.execute("INSERT INTO Site(Id,Boundary) VALUES (1,'SRID=0;POLYGON EMPTY')")
        assert connection.execute("SELECT Boundary,At__X FROM Site").fetchone() == (
            "SRID=0;POLYGON EMPTY",
            None,
        )
        with pytest.raises(ImportError, match="Shapely"):
            register_geometry_operations(connection)
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            connection.execute("SELECT odata_geometry_is_valid(Boundary) FROM Site")


POLYGON = "SRID=0;POLYGON((0 0,6 0,6 6,0 6,0 0),(2 2,2 4,4 4,4 2,2 2))"


def test_points_against_polygon_including_hole_and_boundary(
    db: sqlite3.Connection, ddl: str
) -> None:
    db.executescript(ddl)
    db.executemany(
        "INSERT INTO Site(Id,Boundary,At__present,At__SRID,At__X,At__Y) VALUES (?,?,?,?,?,?)",
        [
            (1, POLYGON, 1, 0, 1, 1),
            (2, POLYGON, 1, 0, 3, 3),
            (3, POLYGON, 1, 0, 6, 1),
            (4, POLYGON, 0, None, None, None),
        ],
    )
    rows = db.execute("""WITH sites AS (
        SELECT Id, Boundary, odata_geometry_point(At__SRID, At__X, At__Y) AS p FROM Site
    ) SELECT odata_geometry_contains(Boundary,p), odata_geometry_intersects(Boundary,p),
             odata_geometry_distance(Boundary,p) FROM sites ORDER BY Id""").fetchall()
    assert rows == [(1, 1, 0.0), (0, 0, 1.0), (0, 1, 0.0), (None, None, None)]
    db.execute("UPDATE Site SET At__SRID=1 WHERE Id=1")
    with pytest.raises(sqlite3.OperationalError):
        db.execute(
            "SELECT odata_geometry_distance(Boundary,odata_geometry_point(At__SRID,At__X,At__Y)) "
            "FROM Site WHERE Id=1"
        )


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (None, None),
        ("SRID=123;LINESTRING EMPTY", 1),
        ("SRID=0;GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(POINT (1 2)))", 1),
        ("SRID=0;POINT ZM (1 2 3 4)", 1),
        (1, 0),
        (b"SRID=0;POINT(0 0)", 0),
        ("SRID=0;POINT(1 x)", 0),
        ("SRID=0;LINESTRING(1 2)", 0),
        ("SRID=0;POINT(Inf 2)", 0),
        ("SRID=0;POINT(1 NaN)", 0),
        ("SRID=0;POLYGON((0 0,2 0,2 2,0 2))", 0),
        ("SRID=0;POLYGON((0 0,2 2,2 0,0 2,0 0))", 0),
        ("SRID=0;POINT(1 2) trailing (3 4)", 0),
        ("SRID=0;POINT((1 2)", 0),
        ("SRID=0;GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(LINEARRING(0 0,1 0,0 1,0 0)))", 0),
        ("SRID=4326;FULLGLOBE", 0),
        ("POINT(1 2)", 0),
    ],
)
def test_planar_validity(db: sqlite3.Connection, value: SQLiteValue, valid: int | None) -> None:
    assert db.execute("SELECT odata_geometry_is_valid(?)", (value,)).fetchone() == (valid,)


@pytest.mark.parametrize("name", ["distance", "contains", "intersects"])
def test_binary_contract(db: sqlite3.Connection, name: str) -> None:
    query = f"SELECT odata_geometry_{name}(?,?)"
    point = "SRID=0;POINT(0 0)"
    for other in ("SRID=1;POINT(0 0)", "SRID=0;POINT(0 x)"):
        with pytest.raises(sqlite3.OperationalError):
            db.execute(query, (point, other))
    for pair in ((None, point), (point, None)):
        assert db.execute(query, pair).fetchone() == (None,)
    assert db.execute(query, (point, "SRID=0;POINT EMPTY")).fetchone() == (
        None if name == "distance" else 0,
    )


def test_distance_uses_xy_and_preserves_srid_identity(db: sqlite3.Connection) -> None:
    srid = "123456789012345678910"
    assert db.execute(
        "SELECT odata_geometry_distance(?,?)",
        (f"srid=000{srid};POINTZ(0 0 1000)", f"SRID={srid};POINTM(3 4 42)"),
    ).fetchone() == (5.0,)
    with pytest.raises(sqlite3.OperationalError):
        db.execute(
            "SELECT odata_geometry_distance(?,?)",
            (f"SRID={srid};POINT(0 0)", f"SRID={srid}0;POINT(0 0)"),
        )
    assert db.execute(
        "SELECT odata_geometry_intersects(?,?)",
        ("SRID=0;LINESTRING(0 0,2 2)", "SRID=0;LINESTRING(0 2,2 0)"),
    ).fetchone() == (1,)


def test_point_builder(db: sqlite3.Connection) -> None:
    sql = "SELECT odata_geometry_point(?,?,?)"
    assert db.execute(sql, ("0003857", "-0", 1.2345678901234567)).fetchone() == (
        "SRID=3857;POINT(-0.0 1.2345678901234567)",
    )
    for args in ((None, 1, 2), (0, None, 2), (0, 1, None)):
        assert db.execute(sql, args).fetchone() == (None,)
    for invalid in ((-1, 0, 0), ("１２", 0, 0), (0, float("inf"), 0), (0, 0, "NaN"), (0, "x", 0)):
        with pytest.raises(sqlite3.OperationalError):
            db.execute(sql, invalid)
