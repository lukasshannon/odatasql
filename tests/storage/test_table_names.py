"""Check the table names published to clients against live SQLite relationships."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def entity(name: str, members: str = "") -> str:
    return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>"""


def compile_schema(declarations: str, index: dict | None = None) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Store">
        {declarations}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships(index))


def test_flattened_names_preserve_entity_nested_and_case_distinct_collections() -> None:
    detail = """<ComplexType Name="Detail"><Property Name="Tags" Type="Collection(Edm.String)"/></ComplexType>"""
    item = entity(
        "Item",
        """<Property Name="Detail" Type="Store.Detail"/>
        <Property Name="Detail__Tags" Type="Collection(Edm.Int32)"/>
        <Property Name="detail__tags" Type="Collection(Edm.Boolean)"/>""",
    )
    sql, report = compile_schema(detail + item + entity("ITEM__DETAIL__TAGS"))
    collections = {c["property"]: q(c["collection_table"]) for c in report["collections"]}
    assert collections.keys() == {"Detail/Tags", "Detail__Tags", "detail__tags"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO ITEM__DETAIL__TAGS VALUES (1)")
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        put = "INSERT INTO {}(owner__Id,ordinal,value) VALUES (1,0,?)"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(put.format(collections["Detail/Tags"]), ("nested",))
        db.execute("UPDATE Item SET Detail__present=1")
        for path, value in (("Detail/Tags", "nested"), ("Detail__Tags", 9), ("detail__tags", 1)):
            db.execute(put.format(collections[path]), (value,))
        for path, value in (("Detail/Tags", "nested"), ("Detail__Tags", 9), ("detail__tags", 1)):
            assert db.execute(f"SELECT value FROM {collections[path]}").fetchall() == [(value,)]
        db.execute("DELETE FROM Item")
        assert all(
            db.execute(f"SELECT count(*) FROM {t}").fetchone() == (0,) for t in collections.values()
        )
        assert db.execute("SELECT * FROM ITEM__DETAIL__TAGS").fetchall() == [(1,)]


def test_case_distinct_entities_and_links_resolve_to_their_own_tables() -> None:
    links = """<NavigationProperty Name="Parts" Type="Collection(Store.Part)"/>
               <NavigationProperty Name="parts" Type="Collection(Store.part)"/>"""
    resources = """<EntityContainer Name="Service"><EntitySet Name="Upper" EntityType="Store.Part"/>
                    <EntitySet Name="Lower" EntityType="Store.part"/></EntityContainer>"""
    sql, report = compile_schema(entity("Kit", links) + entity("Part") + entity("part") + resources)
    resources = report["entity_containers"]["Store.Service"]["resources"]
    upper, lower = (q(resources[k]["table"]) for k in ("Upper", "Lower"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Kit VALUES (1)")
        db.execute(f"INSERT INTO {upper} VALUES (7)")
        db.execute(f"INSERT INTO {lower} VALUES (8)")
        for rel in report["relationships"]:
            role = next(iter(rel["navigation_sources"].values()))
            other = "dependent" if role == "principal" else "principal"
            target, wrong_target = (7, 8) if rel["id"] == "Store.Kit.Parts" else (8, 7)
            (source_col,) = rel["link_columns"][role]
            (target_col,) = rel["link_columns"][other]
            insert = f'INSERT INTO {q(rel["link_table"])}({q(source_col[0])},{q(target_col[0])}) VALUES (1,?)'
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (wrong_target,))
            db.execute(insert, (target,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_companion_link_and_structural_collection_share_a_preferred_table_name() -> None:
    members = """<Property Name="Parts" Type="Collection(Edm.String)"/>
        <NavigationProperty Name="Suppliers" Type="Collection(Store.Supplier)">
          <Annotation Term="Semantics.RelationshipId" String="Kit__Parts"/></NavigationProperty>"""
    index = {
        "relationships": [
            {
                "id": "Kit__Parts",
                "constraints": [],
                "ends": [
                    {"role": "kit", "type": "Store.link_Kit", "multiplicity": "*"},
                    {"role": "supplier", "type": "Store.Supplier", "multiplicity": "*"},
                ],
            }
        ]
    }
    sql, report = compile_schema(entity("link_Kit", members) + entity("Supplier"), index)
    (collection,) = report["collections"]
    (relation,) = report["relationships"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO link_Kit VALUES (4)")
        db.execute("INSERT INTO Supplier VALUES (9)")
        parts = q(collection["collection_table"])
        suppliers = q(relation["link_table"])
        db.execute(f"INSERT INTO {parts} VALUES (4,0,'washer')")
        columns = {
            relation[role]: q(pairs[0][0]) for role, pairs in relation["link_columns"].items()
        }
        source = columns["Store.link_Kit"]
        target = columns["Store.Supplier"]
        db.execute(f"INSERT INTO {suppliers}({source},{target}) VALUES (4,9)")
        assert db.execute(f"SELECT value FROM {parts}").fetchone() == ("washer",)
        assert db.execute(f"SELECT {target} FROM {suppliers}").fetchone() == (9,)


@pytest.mark.parametrize("declared_type", ["Edm.String", "Collection(Edm.String)", "Store.Detail"])
def test_companion_inference_preserves_a_clashing_structural_property(declared_type: str) -> None:
    nav = """<NavigationProperty Name="Supplier" Type="Store.Supplier">
        <Annotation Term="Semantics.RelationshipId" String="Vendor"/></NavigationProperty>"""
    detail = '<ComplexType Name="Detail"><Property Name="Label" Type="Edm.String"/></ComplexType>'
    member = f'<Property Name="Vendor_Id" Type="{declared_type}"/>'
    index = {
        "relationships": [
            {
                "id": "Vendor",
                "constraints": [],
                "ends": [
                    {"role": "supplier", "type": "Store.Supplier", "multiplicity": "0..1"},
                    {"role": "kit", "type": "Store.Kit", "multiplicity": "*"},
                ],
            }
        ]
    }
    sql, report = compile_schema(detail + entity("Kit", member + nav) + entity("Supplier"), index)
    (rel,) = report["relationships"]
    column, key = rel["sql_columns"][0]
    assert key == "Id" and column.lower() != "vendor_id"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Supplier VALUES (5)")
        db.execute(f"INSERT INTO Kit(Id,{q(column)}) VALUES (1,5)")
        if declared_type == "Edm.String":
            db.execute("UPDATE Kit SET Vendor_Id='independent'")
        elif declared_type == "Store.Detail":
            db.execute("UPDATE Kit SET Vendor_Id__present=1, Vendor_Id__Label='independent'")
        else:
            (collection,) = report["collections"]
            db.execute(
                f"""INSERT INTO {q(collection["collection_table"])} VALUES (1,0,'independent')"""
            )
        assert db.execute(f"SELECT {q(column)} FROM Kit").fetchone() == (5,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE Kit SET {q(column)}=10")


@pytest.mark.parametrize("inferred_first", [True, False])
def test_companion_foreign_key_can_share_a_preferred_name_with_a_comparison_column(
    inferred_first: bool,
) -> None:
    members = """<Property Name="Copy_Id" Type="Edm.String"/><Property Name="TargetId" Type="Edm.Int32"/>
        <NavigationProperty Name="Carrier" Type="Store.Carrier">
            <Annotation Term="Semantics.RelationshipId" String="@MATCH/Copy"/></NavigationProperty>
        <NavigationProperty Name="Target" Type="Store.Target">
            <ReferentialConstraint Property="TargetId" ReferencedProperty="Id"/>
            <ReferentialConstraint Property="Copy_Id" ReferencedProperty="Code"/>
            <Annotation Term="Semantics.RelationshipId" String="Assigned"/></NavigationProperty>"""
    source = {"role": "source", "type": "Store.Source", "multiplicity": "*"}
    carrier = {
        "id": "@MATCH/Copy",
        "ends": [{"role": "carrier", "type": "Store.Carrier", "multiplicity": "0..1"}, source],
        "constraints": [],
    }
    target = {
        "id": "Assigned",
        "ends": [{"role": "target", "type": "Store.Target", "multiplicity": "0..1"}, source],
        "constraints": [
            {"dependent": "TargetId", "principal": "Id"},
            {"dependent": "Copy_Id", "principal": "Code"},
        ],
    }
    declarations = (
        entity("Source", members)
        + entity("Carrier")
        + entity("Target", '<Property Name="Code" Type="Edm.String"/>')
    )
    sql, report = compile_schema(
        declarations, {"relationships": [carrier, target] if inferred_first else [target, carrier]}
    )
    inferred = next(r for r in report["relationships"] if r["id"] == carrier["id"])
    column = q(inferred["sql_columns"][0][0])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Carrier VALUES (3)")
        db.execute("INSERT INTO Target VALUES (2,'blue')")
        db.execute(f"INSERT INTO Source(Id,Copy_Id,TargetId,{column}) VALUES (1,'blue',2,3)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Source SET Copy_Id='green'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE Source SET {column}=4")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_companion_constraint_cannot_resolve_to_an_inferred_property() -> None:
    first = """<NavigationProperty Name="First" Type="Store.Target">
        <Annotation Term="Semantics.RelationshipId" String="Primary"/></NavigationProperty>"""
    second = """<NavigationProperty Name="Second" Type="Store.Target">
        <ReferentialConstraint Property="Primary_Id" ReferencedProperty="Id"/>
        <Annotation Term="Semantics.RelationshipId" String="Secondary"/></NavigationProperty>"""
    ends = [
        {"role": "target", "type": "Store.Target", "multiplicity": "0..1"},
        {"role": "source", "type": "Store.Source", "multiplicity": "*"},
    ]
    index = {
        "relationships": [
            {"id": "Primary", "ends": ends, "constraints": []},
            {
                "id": "Secondary",
                "ends": ends,
                "constraints": [{"dependent": "Primary_Id", "principal": "Id"}],
            },
        ]
    }
    with pytest.raises(
        ValueError, match="Secondary: unresolved constraint property Primary_Id -> Id"
    ):
        compile_schema(entity("Target") + entity("Source", first + second), index)


def test_repeated_exact_collection_path_is_rejected() -> None:
    member = '<Property Name="Tags" Type="Collection(Edm.String)"/>'
    detail = f'<ComplexType Name="Detail">{member}{member}</ComplexType>'
    with pytest.raises(ValueError, match="Duplicate member: Item.Detail/Tags"):
        compile_schema(detail + entity("Item", '<Property Name="Detail" Type="Store.Detail"/>'))


def test_reserved_sqlite_prefix_on_entity_and_generated_table() -> None:
    members = '<Property Name="Flags" Type="Collection(Edm.Boolean)"/>'
    sql, report = compile_schema(entity("SQLite_Master", members) + entity("sqlite", members))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for name in ("Store.SQLite_Master", "Store.sqlite"):
            db.execute(f'INSERT INTO {q(report["entities"][name]["table"])} VALUES (4)')
        for collection in report["collections"]:
            db.execute(f'INSERT INTO {q(collection["collection_table"])} VALUES (4,0,1)')
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
