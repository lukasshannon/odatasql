"""Exercise CSDL spatial defaults through the public compiler and ordinary SQLite inserts."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.edm import GeometryCollection
from odatasql.sqlite import apply_insert_defaults
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def metadata(properties: str, types: str = "", version: str = "4.01", references: str = "") -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">{references}
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Map" Alias="M">
      {types}<EntityType Name="Site"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32"
      Nullable="false"/>{properties}</EntityType></Schema></DataServices></Edmx>"""


def property_xml(kind: str, source: str) -> str:
    return f'<Property Name="Shape" Type="{kind}" DefaultValue="{source}"/>'


@pytest.mark.parametrize(
    ("kind", "source", "wkt"),
    [
        (
            "GeometryLineString",
            "LineString%28%2B1.00 -0%2c3E%2B1 4%29",
            "LINESTRING(+1.00 -0,3E+1 4)",
        ),
        (
            "GeographyPolygon",
            "Polygon((0 0,2 0,2 2,0 0),(1 1,1 1.2,1.2 1,1 1))",
            "POLYGON((0 0,2 0,2 2,0 0),(1 1,1 1.2,1.2 1,1 1))",
        ),
        (
            "GeometryMultiPoint",
            "MultiPoint((0 1 2 3),(4 5 6 7))",
            "MULTIPOINT((0 1 2 3),(4 5 6 7))",
        ),
        (
            "GeographyMultiLineString",
            "MultiLineString((0 0,2 1),(2 2,3 2))",
            "MULTILINESTRING((0 0,2 1),(2 2,3 2))",
        ),
        (
            "GeometryMultiPolygon",
            "MultiPolygon(((0 0,2 2,0 2,0 0)))",
            "MULTIPOLYGON(((0 0,2 2,0 2,0 0)))",
        ),
        (
            "GeographyCollection",
            "Collection(Point(1 2),Collection(MultiPoint(),MultiLineString(),MultiPolygon()))",
            "GEOMETRYCOLLECTION(POINT(1 2),GEOMETRYCOLLECTION(MULTIPOINT EMPTY,MULTILINESTRING EMPTY,MULTIPOLYGON EMPTY))",
        ),
        ("Geography", "Point(3 4)", "POINT(3 4)"),
        ("Geometry", "cOlLeCtIoN(mUlTiPoInT(%29%29", "GEOMETRYCOLLECTION(MULTIPOINT EMPTY)"),
    ],
)
def test_omitted_value_uses_decoded_ewkt_and_explicit_null_survives(
    kind: str, source: str, wkt: str
) -> None:
    srid = 4326 if kind.startswith("Geography") else 0
    model = Model(metadata(property_xml("Edm." + kind, f"sRiD={srid:05}%3B{source}")))
    sql, report = compile_model(model, [])
    assert report["entities"]["Map.Site"]["properties"]["Shape"]["sqlite_type"] == "TEXT"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        db.execute("INSERT INTO Site(Id,Shape) VALUES(2,NULL)")
        assert db.execute("SELECT Shape FROM Site ORDER BY Id").fetchall() == [
            (f"SRID={srid};{wkt}",),
            (None,),
        ]


@pytest.mark.parametrize(
    ("kind", "literal"),
    [
        ("GeometryLineString", "SRID=0;LineString(1 2)"),
        ("GeometryPolygon", "SRID=0;Polygon((0 0,2 1,1 1,00 0))"),
        ("GeometryPolygon", "SRID=0;Polygon()"),
        ("GeometryCollection", "SRID=0;Collection()"),
        ("GeometryMultiPoint", "SRID=0;MultiPoint(1 2,3 4)"),
        ("GeometryCollection", "SRID=0;Collection(Point(1 2,3 4))"),
        ("GeographyCollection", "SRID=0;Collection(Point(1 2))"),
        ("GeometryCollection", "SRID=0;Collection(Point(1 2),)"),
        ("GeometryCollection", "SRID=0;Collection(Point(1 2))junk"),
        ("Geometry", "SRID=100000;Point(0 0)"),
        ("GeometryMultiPolygon", "SRID=0;Polygon((0 0,2 0,0 2,0 0))"),
        ("GeometryLineString", "SRID=0;LineString(0 0,1_0 2)"),
        ("GeometryLineString", "SRID=0;LineString(0 0,1E999 2)"),
        ("GeometryMultiPoint", "SRID=0;MultiPoint((1 2),(3 4 5 6 7))"),
        ("Geometry", "SRID=0;Point(0%252B1 2)"),
        ("Geometry", "SRID=0;Point(0%201)"),
    ],
)
def test_invalid_declarations_fail_with_property_and_type(kind: str, literal: str) -> None:
    model = Model(metadata(property_xml("Edm." + kind, literal)))
    with pytest.raises(ValueError, match=rf"Shape: invalid Edm\.{kind} DefaultValue"):
        compile_model(model, [])


@pytest.mark.parametrize(("entry_version", "domain_version"), [("4.01", "4.0"), ("4.0", "4.01")])
def test_named_type_inside_optional_parent_uses_source_version(
    entry_version: str, domain_version: str
) -> None:
    domain = metadata(
        "",
        version=domain_version,
        types="""<TypeDefinition Name="Routes" UnderlyingType="Edm.GeometryCollection"
        SRID="variable"/><ComplexType Name="Info"><Property Name="Plan" Type="M.Routes"
        DefaultValue="SRID=375;Collection(LineString(0 0 1,1 0 4))"/></ComplexType>""",
    )
    entry = metadata(
        '<Property Name="Info" Type="D.Info"/>',
        version=entry_version,
        references='<Reference Uri="domain"><Include Namespace="Domain" Alias="D"/></Reference>',
    )
    model = Model(
        entry, references={"domain": domain.replace('Namespace="Map"', 'Namespace="Domain"')}
    )
    if domain_version == "4.0":
        with pytest.raises(
            ValueError, match="4.0 spatial defaults require exactly two coordinates"
        ):
            compile_model(model, [])
    else:
        sql, report = compile_model(model, [])
        table = report["entities"]["Map.Site"]["table"]
        row = apply_insert_defaults(report, table, {"Id": 1, "Info__present": 1})
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(sql)
            db.execute(
                f'INSERT INTO "{table}"(Id,Info__present,Info__Plan) VALUES(:Id,:Info__present,:Info__Plan)',
                row,
            )
            db.execute(f'INSERT INTO "{table}"(Id) VALUES(2)')
            assert db.execute(f'SELECT Info__Plan FROM "{table}" ORDER BY Id').fetchall() == [
                ("SRID=375;GEOMETRYCOLLECTION(LINESTRING(0 0 1,1 0 4))",),
                (None,),
            ]


def test_deep_collections_and_large_coordinate_sequences_do_not_depend_on_python_recursion() -> (
    None
):
    depth = 1200
    line = "LineString(" + ",".join(f"{i} 0" for i in range(3000)) + ")"
    source = "SRID=0;" + "Collection(" * depth + line + ")" * depth
    assert GeometryCollection.from_csdl_default(source, "0") == (
        "SRID=0;" + "GEOMETRYCOLLECTION(" * depth + line.upper() + ")" * depth
    )
    with pytest.raises(ValueError, match="closing parenthesis"):
        GeometryCollection.from_csdl_default(source[:-1], "0")
