"""Entity creation defaults must never choose the owner or ends of an independent row."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport, SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def recipe(declarations: str) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Books" Alias="B">
      {declarations}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())


KEYED = """
  <TypeDefinition Name="Code" UnderlyingType="Edm.Decimal" Precision="5" Scale="2"/>
  <ComplexType Name="Part"><Property Name="Names" Type="Collection(Edm.String)"/></ComplexType>
  <EntityType Name="Entry"><Key><PropertyRef Name="Code"/><PropertyRef Name="Locale"/></Key>
    <Property Name="Code" Type="B.Code" DefaultValue="7.00" Nullable="false"/>
    <Property Name="Locale" Type="Edm.String" MaxLength="2" DefaultValue="en" Nullable="false"/>
    <Property Name="Parts" Type="Collection(B.Part)" Nullable="false"/>
    <NavigationProperty Name="Related" Type="Collection(B.Entry)"/>
  </EntityType>"""


def insert(db: sqlite3.Connection, table: str, values: Mapping[str, SQLiteValue]) -> None:
    columns = ",".join(map(q, values))
    parameters = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO {q(table)} ({columns}) VALUES ({parameters})", tuple(values.values()))


@pytest.mark.parametrize("shared", [False, True])
def test_omitted_key_components_cannot_attach_collection_or_link_rows_to_an_existing_entity(
    shared: bool,
) -> None:
    sets = (
        """<EntityContainer Name="Api"><EntitySet Name="New" EntityType="B.Entry"/>
             <EntitySet Name="Old" EntityType="B.Entry"/></EntityContainer>"""
        if shared
        else ""
    )
    sql, mapping = recipe(KEYED + sets)
    scope = {"@set": "Books.Api/New"} if shared else {}
    key = {**scope, "Code": "7", "Locale": "en"}
    outer, inner = mapping["collections"]
    (relation,) = mapping["relationships"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        if shared:
            insert(db, "Entry", scope)
        else:
            db.execute("INSERT INTO Entry DEFAULT VALUES")
        assert db.execute("SELECT Code,Locale FROM Entry").fetchone() == ("7", "en")

        part_owner = dict(zip(outer["owner_columns"], key.values(), strict=True))
        nested_owner = dict(zip(inner["owner_columns"], [*key.values(), 0], strict=True))
        endpoints = {
            child: key[parent]
            for pairs in relation["link_columns"].values()
            for child, parent in pairs
        }
        rows: list[tuple[str, Mapping[str, SQLiteValue], dict[str, SQLiteValue]]] = [
            (outer["collection_table"], part_owner, {"ordinal": 0}),
            (inner["collection_table"], nested_owner, {"ordinal": 0, "value": "name"}),
            (relation["link_table"], endpoints, {}),
        ]
        for table, reference, data in rows:
            for omitted in reference:
                partial = {name: value for name, value in reference.items() if name != omitted}
                with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
                    insert(db, table, {**partial, **data})
            insert(db, table, {**reference, **data})
            assert db.execute(f"SELECT count(*) FROM {q(table)}").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "kind", ["Collection(Edm.Int32)", "Collection(B.Code)", "B.Part", "Collection(B.Part)"]
)
def test_default_on_a_structured_property_is_rejected_before_flattening(kind: str) -> None:
    declaration = f'<Property Name="Misplaced" Type="{kind}" DefaultValue="7"/>'
    with pytest.raises(
        ValueError,
        match=r"Entry\.Misplaced: DefaultValue requires a scalar primitive or enumeration",
    ):
        recipe(
            KEYED.replace(
                '<NavigationProperty Name="Related"',
                declaration + '<NavigationProperty Name="Related"',
            )
        )


def test_named_spatial_srid_is_used_when_allocating_point_columns() -> None:
    ddl, mapping = recipe("""
      <TypeDefinition Name="Position" UnderlyingType="Edm.GeometryPoint" SRID="variable"/>
      <EntityType Name="Site"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Position" Type="B.Position" Nullable="false"/></EntityType>""")
    assert mapping["structured_properties"][0]["srid"] == "variable"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute("INSERT INTO Site(Id,Position__X,Position__Y) VALUES (1,1,2)")
        db.execute(
            "INSERT INTO Site(Id,Position__X,Position__Y,Position__SRID) VALUES (1,1,2,3857)"
        )
        assert db.execute("SELECT Position__SRID FROM Site").fetchone() == (3857,)


@pytest.mark.parametrize(
    ("underlying", "facet", "value", "override"),
    [
        ("Edm.Decimal", "Precision", "5", "9"),
        ("Edm.Decimal", "Scale", "2", "2"),
        ("Edm.DateTimeOffset", "Precision", "3", "7"),
        ("Edm.GeometryPoint", "SRID", "42", "variable"),
        ("Edm.GeographyLineString", "SRID", "4326", "4326"),
    ],
)
@pytest.mark.parametrize("collection", [False, True])
def test_named_type_facets_cannot_be_respecified_in_nested_or_collection_properties(
    underlying: str, facet: str, value: str, override: str, collection: bool
) -> None:
    prop_type = "Collection(B.Measure)" if collection else "B.Measure"
    metadata = f"""
      <TypeDefinition Name="Measure" UnderlyingType="{underlying}" {facet}="{value}"/>
      <ComplexType Name="Detail"><Property Name="Reading" Type="{prop_type}" {facet}="{override}"/></ComplexType>
      <EntityType Name="Observation"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Detail" Type="B.Detail"/></EntityType>"""
    with pytest.raises(ValueError, match=f"{facet} is already specified by Books.Measure"):
        recipe(metadata)
