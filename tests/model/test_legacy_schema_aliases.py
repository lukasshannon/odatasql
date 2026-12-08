"""Follow schema-scoped legacy aliases from capture inventory through relational storage."""

import sqlite3
from collections.abc import Callable
from contextlib import closing

import pytest

from odatasql.capture.generic import inventory
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

V3 = "http://schemas.microsoft.com/ado/2009/11/edm"


def schema(namespace: str, body: str) -> str:
    return f'<Schema xmlns="{V3}" xmlns:ext="urn:extension" Namespace="{namespace}" Alias="Self">{body}</Schema>'


def document(*schemas: str) -> str:
    return (
        '<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0"><DataServices>'
        + "".join(schemas)
        + "</DataServices></Edmx>"
    )


def regions() -> list[str]:
    result = []
    for region, typ in [("East", "Edm.Int32"), ("West", "Edm.String")]:
        values = schema(
            region + ".Values",
            f"""
          <ComplexType Name="Code"><Property Name="Value" Type="{typ}" Nullable="false"/></ComplexType>
          <EntityType Name="Owner"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
          <EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <Property Name="OwnerId" Type="Edm.Int32" Nullable="false"/>
            <NavigationProperty Name="{region}Owner" Relationship="Self.Link" FromRole="Node" ToRole="Owner"/>
          </EntityType><EntityType Name="Shipment" BaseType="Self.Node"/>
          <Association Name="Link"><End Role="Owner" Type="Self.Owner" Multiplicity="1"/>
            <End Role="Node" Type="Self.Node" Multiplicity="*"/>
            <ReferentialConstraint><Principal Role="Owner"><PropertyRef Name="Id"/></Principal>
              <Dependent Role="Node"><PropertyRef Name="OwnerId"/></Dependent></ReferentialConstraint>
          </Association><EntityContainer Name="Catalog"><EntitySet Name="Owners" EntityType="Self.Owner"/></EntityContainer>
        """,
        )
        store = schema(
            region + ".Store",
            f"""
          <Using Alias="T" Namespace="{region}.Values"/><ext:Using Alias="T" Namespace="Unrelated"/>
          <EntityType Name="Parcel" BaseType="T.Shipment"><Property Name="Codes" Type="Collection">
            <TypeRef Type="T.Code" Nullable="false"/></Property></EntityType>
          <EntityContainer Name="{region}Depot"><EntitySet Name="Loads" EntityType="Self.Parcel"/>
            <AssociationSet Name="Assignments" Association="T.Link">
              <End Role="Owner" EntitySet="T.Catalog.Owners"/><End Role="Node" EntitySet="Loads"/>
            </AssociationSet></EntityContainer>
        """,
        )
        result.extend([store, values])
    return result


@pytest.mark.parametrize("reverse", [False, True])
def test_capture_uses_the_declaring_schema_at_each_inheritance_step(reverse: bool) -> None:
    schemas = regions()
    result = inventory(document(*(reversed(schemas) if reverse else schemas)))
    sets = {s["container"]: s for s in result["entity_sets"] if s["name"] == "Loads"}
    for region in ("East", "West"):
        assert sets[region + "Depot"]["navigation"] == [region + "Owner"]
        assert sets[region + "Depot"]["type"] == "Self.Parcel"
    original = next(s for s in result["schemas"] if s["attributes"]["Namespace"] == "East.Store")
    parcel = next(child for child in original["children"] if child["kind"] == "EntityType")
    assert parcel["attributes"]["BaseType"] == "T.Shipment"


@pytest.mark.parametrize("reverse", [False, True])
def test_recipe_binds_each_foreign_key_and_collection_to_its_local_import(reverse: bool) -> None:
    schemas = regions()
    model = Model(document(*(reversed(schemas) if reverse else schemas)))
    sql, report = compile_model(model, model.relationships())
    collections = {m["owner_table"]: m for m in report["collections"]}
    relations = {r["id"]: r for r in report["relationships"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for number, region in enumerate(("East", "West"), 1):
            ns = region + ".Values"
            store = region + ".Store"
            node = report["entities"][ns + ".Node"]["table"]
            owner = report["entities"][ns + ".Owner"]["table"]
            shipment = report["entities"][ns + ".Shipment"]["table"]
            parcel = report["entities"][store + ".Parcel"]["table"]
            collection = collections[parcel]
            assert collection["item_type"] == ns + ".Code"
            assert relations[ns + ".Link"]["set_bindings"]["principal"] == {
                ns + ".Catalog/Owners": [store + "." + region + "Depot/Loads"]
            }
            assert any(
                fk[2] == owner and fk[3] == "OwnerId"
                for fk in db.execute(f'PRAGMA foreign_key_list("{node}")')
            )
            db.execute(f'INSERT INTO "{owner}"(Id) VALUES (?)', (number,))
            db.execute(f'INSERT INTO "{node}"(Id,OwnerId) VALUES (1,?)', (number,))
            db.execute(f'INSERT INTO "{shipment}"(Id) VALUES (1)')
            db.execute(f'INSERT INTO "{parcel}"(Id) VALUES (1)')
            table = collection["collection_table"]
            stmt = f'INSERT INTO "{table}"(owner__Id,ordinal,value__Value) VALUES (1,0,?)'
            if region == "East":
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute(stmt, ("alpha",))
            value = 1 if region == "East" else "alpha"
            db.execute(stmt, (value,))
            assert db.execute(f'SELECT value__Value FROM "{table}"').fetchone() == (value,)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f'UPDATE "{node}" SET OwnerId=?', (3 - number,))


def test_import_from_a_sibling_schema_cannot_supply_an_undeclared_alias() -> None:
    schemas = regions()
    schemas[0] = schemas[0].replace('<Using Alias="T" Namespace="East.Values"/>', "")
    xml = document(*schemas)
    model = Model(xml)
    with pytest.raises(ValueError, match="Invalid BaseType chain at T.Shipment"):
        compile_model(model, model.relationships())
    loads = [s for s in inventory(xml)["entity_sets"] if s["name"] == "Loads"]
    assert {s["container"]: s["navigation"] for s in loads} == {
        "EastDepot": [],
        "WestDepot": ["WestOwner"],
    }


@pytest.mark.parametrize("read", [Model, inventory])
def test_conflicting_imports_in_a_single_schema_name_the_alias_and_owner(
    read: Callable[[str], object],
) -> None:
    xml = document(
        schema("A", '<Using Alias="X" Namespace="Left"/><Using Alias="X" Namespace="Right"/>')
    )
    with pytest.raises(ValueError, match="A: .*alias X"):
        read(xml)
