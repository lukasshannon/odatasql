"""Round-trip OData point defaults as groups of named SQLite coordinate columns."""

import json
import math
import sqlite3
import subprocess
import sys
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.edm import GeographyPoint, GeometryPoint
from odatasql.sqlite import MappingReport, SQLiteValue, apply_insert_defaults
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def metadata(
    point: str,
    *,
    version: str = "4.01",
    facets: str = "",
    declarations: str = "",
    properties: str = "",
) -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Map" Alias="M">
        {declarations}
        <EntityType Name="Site"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Position" Type="Edm.GeographyPoint" DefaultValue="{point}" {facets}/>
          {properties}
        </EntityType>
      </Schema></DataServices></Edmx>"""


def compile_xml(xml: str | bytes) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


def insert(
    db: sqlite3.Connection, mapping: MappingReport, table: str, values: Mapping[str, SQLiteValue]
) -> None:
    row = apply_insert_defaults(mapping, table, values)
    columns = ", ".join(map(q, row))
    params = ", ".join("?" for _ in row)
    db.execute(f"INSERT INTO {q(table)} ({columns}) VALUES ({params})", tuple(row.values()))


def test_cli_publishes_group_defaults_using_actual_physical_names(tmp_path: Path) -> None:
    source = tmp_path / "model.edmx"
    source.write_text(
        metadata(
            "SRID=4326;Point(1.5 -2 3E1 -0)",
            properties="""
      <Property Name="Position__present" Type="Edm.String"/>
      <Property Name="Position__X" Type="Edm.String"/>""",
        )
    )
    recipe = tmp_path / "recipe"
    subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(recipe)], check=True
    )
    mapping = json.loads((recipe / "mapping.json").read_bytes())
    props = mapping["entities"]["Map.Site"]["properties"]
    columns = [props["Position/" + axis]["column"] for axis in ("@present", "X", "Y", "Z", "M")]
    marker, x, y, z, m = columns
    assert marker != "Position__present" and x != "Position__X"
    assert mapping["point_defaults"]["Site"]["Position"] == {
        "parent_presence_column": None,
        "columns": {marker: 1, x: 1.5, y: -2.0, z: 30.0, m: "-0"},
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((recipe / "schema.sql").read_text())
        rows: list[dict[str, SQLiteValue]] = [
            {"Id": 1, "Position__X": "a separate property"},
            {"Id": 2, marker: 0},
            {"Id": 3, marker: 1, x: 9, y: 8},
        ]
        for values in rows:
            original = values.copy()
            insert(db, mapping, "Site", values)
            assert original == values
        for incomplete in ({marker: 1}, {x: 9}, {marker: 1, y: 8}):
            with pytest.raises(sqlite3.IntegrityError):
                insert(db, mapping, "Site", {"Id": 4, **incomplete})
        fields = ",".join(map(q, columns))
        assert db.execute(f"SELECT {fields} FROM Site ORDER BY Id").fetchall() == [
            (1, 1.5, -2.0, 30.0, "-0"),
            (0, None, None, None, None),
            (1, 9, 8, None, None),
        ]


def test_required_default_inside_optional_complex_property_and_collection() -> None:
    declarations = """
      <TypeDefinition Name="LocalPoint" UnderlyingType="Edm.GeometryPoint" SRID="variable"/>
      <ComplexType Name="Stop"><Property Name="At" Type="M.LocalPoint" Nullable="false"
          DefaultValue="srid=03857;POINT(-0 2E-1)"/></ComplexType>"""
    properties = """
      <Property Name="Stop" Type="M.Stop"/>
      <Property Name="Stops" Type="Collection(M.Stop)"/>"""
    sql, mapping = compile_xml(
        metadata("SRID=4326;Point(0 0)", declarations=declarations, properties=properties)
    )
    (child,) = mapping["collections"]
    table = child["collection_table"]
    assert {
        (entry["table"], entry["column"], entry["member"])
        for entry in mapping["type_definitions"]["Map.LocalPoint"]["columns"]
    } == {
        (target, f"{prefix}__At__{member}", member)
        for target, prefix in (("Site", "Stop"), (table, "value"))
        for member in ("X", "Y", "Z", "M", "SRID")
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for target, prefix, base in (("Site", "Stop", {}), (table, "value", {"owner__Id": 1})):
            key = "Id" if target == "Site" else "ordinal"
            marker = prefix + "__present"
            for i, supplied in enumerate(
                (
                    {},
                    {marker: 1},
                    {
                        marker: 1,
                        prefix + "__At__X": 9,
                        prefix + "__At__Y": 8,
                        prefix + "__At__SRID": 123,
                    },
                ),
                start=1,
            ):
                insert(db, mapping, target, {**base, key: i, **supplied})
            fields = ",".join(q(prefix + "__At__" + axis) for axis in ("X", "Y", "SRID"))
            assert db.execute(f"SELECT {fields} FROM {q(target)} ORDER BY {q(key)}").fetchall() == [
                (None, None, None),
                ("-0", 0.2, 3857),
                (9, 8, 123),
            ]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute(f"UPDATE {q(table)} SET value__At__SRID=-1 WHERE ordinal=2")
        with pytest.raises(ValueError, match="SRID must be non-negative"):
            GeometryPoint.to_sql({"X": 7, "Y": 6, "SRID": -1})
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_required_point_default_does_not_complete_a_partially_supplied_value() -> None:
    sql, mapping = compile_xml(metadata("SRID=4326;Point(%2B1 NaN INF)", facets='Nullable="false"'))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(db, mapping, "Site", {"Id": 1})
        insert(db, mapping, "Site", {"Id": 2, "Position__X": 0, "Position__Y": 0})
        with pytest.raises(sqlite3.IntegrityError):
            insert(db, mapping, "Site", {"Id": 3, "Position__Y": 2})
        assert db.execute(
            "SELECT Position__X,Position__Y,Position__Z FROM Site ORDER BY Id"
        ).fetchall() == [(1.0, "NaN", "INF"), (0, 0, None)]


def test_nullable_point_default_obeys_both_parent_and_property_presence() -> None:
    declarations = """<ComplexType Name="Details"><Property Name="Home" Type="Edm.GeometryPoint"
      DefaultValue="SRID=0;Point(4 5)"/></ComplexType>"""
    sql, mapping = compile_xml(
        metadata(
            "SRID=4326;Point(1 2)",
            declarations=declarations,
            properties='<Property Name="Details" Type="M.Details"/>',
        )
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for i, supplied in enumerate(
            ({}, {"Details__present": 1}, {"Details__present": 1, "Details__Home__present": 0}),
            start=1,
        ):
            insert(db, mapping, "Site", {"Id": i, **supplied})
        assert db.execute(
            "SELECT Details__Home__present,Details__Home__X,Details__Home__Y "
            "FROM Site ORDER BY Id"
        ).fetchall() == [(0, None, None), (1, 4, 5), (0, None, None)]


def test_two_dimensional_odata_40_default_honors_fixed_srid_and_escaped_punctuation() -> None:
    sql, mapping = compile_xml(
        metadata("sRiD=4326%3BpOint%28%2B6 -2%29", version="4.0", facets='SRID="+004326"')
    )
    assert mapping["structured_properties"][0]["srid"] == "4326"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(db, mapping, "Site", {"Id": 1})
        assert db.execute("SELECT Position__X,Position__Y,Position__Z FROM Site").fetchone() == (
            6,
            -2,
            None,
        )


@pytest.mark.parametrize("srid", ["-1", "4_326", "NaN"])
def test_invalid_srid_facet_fails_even_without_a_point_default(srid: str) -> None:
    doc = metadata("SRID=4326;Point(1 2)", facets=f'SRID="{srid}"')
    with pytest.raises(ValueError, match="Invalid Edm.GeographyPoint SRID facet"):
        compile_xml(doc.replace(' DefaultValue="SRID=4326;Point(1 2)"', ""))


@pytest.mark.parametrize(
    "point",
    [
        "Point(1 2)",
        "SRID=4326;LineString(1 2,3 4)",
        "SRID=4326;Point(1)",
        "SRID=4326;Point(1 2 3 4 5)",
        "SRID=4326;Point(1_0 2)",
        "SRID=4326;Point(infinity 0)",
        "SRID=4326;Point(0 2)extra",
        "SRID=3857;Point(1 2)",
        "SRID=123456;Point(1 2)",
    ],
)
def test_invalid_default_names_property_and_type(point: str) -> None:
    with pytest.raises(
        ValueError, match=r"Site\.Position: invalid Edm.GeographyPoint DefaultValue"
    ):
        compile_xml(metadata(point))


@pytest.mark.parametrize(("entry_version", "model_version"), [("4.0", "4.01"), ("4.01", "4.0")])
def test_dimension_count_uses_the_version_of_the_document_that_declares_the_default(
    entry_version: str, model_version: str
) -> None:
    root = f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{entry_version}">
      <Reference Uri="types.xml"><Include Namespace="Map"/></Reference><DataServices/></Edmx>"""
    model = Model(
        root, references={"types.xml": metadata("SRID=4326;Point(1 2 3)", version=model_version)}
    )
    if model_version == "4.0":
        with pytest.raises(
            ValueError, match="4.0 spatial defaults require exactly two coordinates"
        ):
            compile_model(model, model.relationships())
    else:
        _, report = compile_model(model, model.relationships())
        assert report["point_defaults"]["Site"]["Position"]["columns"]["Position__Z"] == 3.0


@pytest.mark.parametrize(("facet", "srid"), [("", "4326"), ("3857", 3857), ("variable", 3857)])
def test_point_codec_returns_the_axes_declared_by_the_recipe(facet: str, srid: str | int) -> None:
    facets = {"SRID": facet} if facet else {}
    attribute = f'SRID="{facet}"' if facet else ""
    sql, mapping = compile_xml(metadata(f"SRID={srid};Point(1 2)", facets=attribute))
    encoded = GeographyPoint.to_sql({"X": "-0", "Y": 2, "M": 9, "SRID": srid}, facets=facets)
    expected = {"X": "-0", "Y": 2.0, "M": 9.0}
    if facet == "variable":
        expected["SRID"] = 3857
    assert encoded == expected
    fields = mapping["entities"]["Map.Site"]["properties"]
    names = {axis: fields["Position/" + axis]["column"] for axis in encoded}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(
            db,
            mapping,
            "Site",
            {"Id": 1, "Position__present": 1, **{names[k]: v for k, v in encoded.items()}},
        )
        stored = db.execute(f"SELECT {', '.join(map(q,names.values()))} FROM Site").fetchone()
        decoded = GeographyPoint.from_sql(dict(zip(names, stored, strict=True)), facets=facets)
        assert math.copysign(1, decoded["X"]) == -1
        assert decoded["Y"] == 2 and decoded["M"] == 9
        assert decoded["SRID"] == int(srid)


def test_point_codec_distinguishes_fixed_variable_and_unspecified_facets() -> None:
    point = {"X": 1, "Y": 2}
    with pytest.raises(ValueError, match="requires.*SRID"):
        GeometryPoint.to_sql(point, facets={"SRID": "variable"})
    with pytest.raises(ValueError, match="disagrees"):
        GeometryPoint.to_sql({**point, "SRID": 4326}, facets={})
    assert GeometryPoint.to_sql({**point, "SRID": 0}) == {**point, "SRID": 0}
    assert GeometryPoint.to_sql(point, facets={}) == point
    assert GeometryPoint.to_sql({**point, "SRID": 3857}, facets={"SRID": "+003857"}) == point


def test_fixed_point_srid_can_exceed_a_coordinate_rows_int32_column() -> None:
    srid = "4" + "0" * 24
    facets = {"SRID": srid}
    encoded = GeometryPoint.to_sql({"X": 0, "Y": 0, "SRID": srid}, facets=facets)
    assert GeometryPoint.from_sql(encoded, facets=facets)["SRID"] == int(srid)
    with pytest.raises(ValueError, match="Outside Int32 range"):
        GeometryPoint.to_sql({"X": 0, "Y": 0, "SRID": srid}, facets={"SRID": "variable"})
    with pytest.raises(ValueError, match="requires.*SRID"):
        GeometryPoint.from_sql(encoded, facets={"SRID": "variable"})


def test_absent_point_coordinates_do_not_decode_as_a_fixed_srid_point() -> None:
    with pytest.raises(ValueError, match="requires X and Y"):
        GeographyPoint.from_sql({"X": None, "Y": None}, facets={})


def test_fixed_srid_comparison_accepts_leading_zeroes_before_binding() -> None:
    padded = "+" + "0" * 5000 + "4326"
    encoded = GeographyPoint.to_sql({"X": 1, "Y": 3, "SRID": padded}, facets={"SRID": padded})
    assert encoded == {"X": 1, "Y": 3}
    assert GeographyPoint.from_sql(encoded, facets={"SRID": padded})["SRID"] == 4326


def test_point_descriptor_exposes_checks_through_its_coordinate_members() -> None:
    with pytest.raises(ValueError, match="requires named coordinate columns"):
        GeographyPoint.checks("Location", {}, [])
    assert [member.attrib["Name"] for member in GeographyPoint.members({})] == ["X", "Y", "Z", "M"]


@pytest.mark.parametrize("version", ["4.0", "4.01"])
def test_modern_spatial_properties_require_lowercase_variable(version: str) -> None:
    with pytest.raises(ValueError, match="SRID facet"):
        compile_xml(metadata("SRID=4326;Point(1 2)", version=version, facets='SRID="Variable"'))
