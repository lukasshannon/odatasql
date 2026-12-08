"""Compile both directions of a navigation paired through an inline complex value."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.columns import q


def catalog(
    *,
    reverse: bool = False,
    partner: str = "Home/Links/Label",
    many: bool = False,
    indexed: bool = False,
    inverse_type: str = "Collection(S.Item)",
    container: str = "",
    delete: str = "",
    home_type: str = "S.Address",
    containment: bool = False,
) -> Model:
    label_type = "Collection(S.Label)" if many else "S.Label"
    constraint = (
        "" if many else '<ReferentialConstraint Property="LabelId" ReferencedProperty="Id"/>'
    )
    tag = '<Annotation Term="Semantics.RelationshipId" String="LabeledItems"/>' if indexed else ""
    contains = ' ContainsTarget="true"' if containment else ""
    required_owner = ' Nullable="false"' if containment else ""
    declarations = [
        f"""<ComplexType Name="Links">
            <Property Name="LabelId" Type="Edm.Int32"/>
            <NavigationProperty Name="Label" Type="{label_type}"{contains}>{constraint}</NavigationProperty>
        </ComplexType>""",
        '<ComplexType Name="SpecialLinks" BaseType="S.Links"/>',
        '<ComplexType Name="Address"><Property Name="Links" Type="S.SpecialLinks"/></ComplexType>',
        f"""<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <Property Name="Home" Type="{home_type}"/><Property Name="Work" Type="S.Address"/>
        </EntityType>""",
        f"""<EntityType Name="Label"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <NavigationProperty Name="Items" Type="{inverse_type}" Partner="{partner}"{required_owner}>{tag}{delete}</NavigationProperty>
        </EntityType>""",
    ]
    if reverse:
        declarations.reverse()
    return Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" Alias="S" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        {"".join(declarations)}{container}</Schema></edmx:DataServices></edmx:Edmx>"""
    )


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_inverse_uses_only_the_named_occurrence(reverse: bool, indexed: bool) -> None:
    model = catalog(reverse=reverse, indexed=indexed)
    index = (
        {
            "relationships": [
                {
                    "id": "LabeledItems",
                    "ends": [
                        {"role": "label", "type": "Catalog.Label", "multiplicity": "0..1"},
                        {"role": "items", "type": "Catalog.Item", "multiplicity": "*"},
                    ],
                    "constraints": [{"dependent": "Home/Links/LabelId", "principal": "Id"}],
                }
            ]
        }
        if indexed
        else None
    )
    sql, report = compile_model(model, model.relationships(index))
    assert report["summary"]["declared_relationships"] == 2
    assert report["summary"]["inferred_relationships"] == []
    (inverse,) = report["relationships"]
    assert inverse["navigation_sources"] == {
        "Catalog.Label.Items": "principal",
        "Catalog.Item.Home/Links/Label": "dependent",
    }
    locations = {
        loc["property"]: loc
        for loc in report["complex_navigations"]["Catalog.Links.Label"]["locations"]
    }
    assert locations["Home/Links/Label"]["sql_columns"] == inverse["sql_columns"]
    assert locations["Work/Links/Label"]["sql_columns"] != inverse["sql_columns"]
    assert locations["Home/Links/Label"]["partner"] == "Catalog.Label.Items"
    assert locations["Home/Links/Label"]["relationship_id"] == inverse["id"]
    assert "partner" not in locations["Work/Links/Label"]
    groups = dict(PropertyMappings(model, report).groups())
    direct = next(row for row in groups["Catalog.Label"] if row.source == "Items")
    nested = next(row for row in groups["Catalog.Item"] if row.source == "Home/Links/Label")
    assert (
        set(direct.targets)
        == set(nested.targets)
        == {("Item", "Home__Links__LabelId"), ("Label", "Id")}
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Label VALUES (1),(2)")
        db.execute("""INSERT INTO Item
            (Id, Home__present, Home__Links__present, Home__Links__LabelId,
             Work__present, Work__Links__present, Work__Links__LabelId)
            VALUES (9,1,1,1,1,1,2),(10,0,0,NULL,1,1,1)""")
        ((column, key),) = inverse["sql_columns"]
        assert db.execute(
            f"SELECT Item.Id FROM Label JOIN Item ON Item.{q(column)} = Label.{q(key)} WHERE Label.Id=1"
        ).fetchall() == [(9,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_partner_collection_shares_one_bridge_and_preserves_its_presence_guard() -> None:
    model = catalog(many=True)
    sql, report = compile_model(model, model.relationships())
    assert report["summary"]["declared_relationships"] == 0
    assert len(report["summary"]["inferred_relationships"]) == 2
    (inverse,) = report["relationships"]
    home, work = sorted(
        report["complex_navigations"]["Catalog.Links.Label"]["locations"],
        key=lambda loc: loc["property"],
    )
    assert home["link_table"] == inverse["link_table"] != work["link_table"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (1)")
        db.execute("INSERT INTO Label (Id) VALUES (2)")
        link = q(home["link_table"])
        insert = f"INSERT INTO {link} ({q(home['owner_columns'][0][0])}, {q(home['target_columns'][0][0])}) VALUES (1,2)"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert)
        db.execute("UPDATE Item SET Home__present=1, Home__Links__present=1")
        db.execute(insert)
        assert db.execute(f"SELECT COUNT(*) FROM {link}").fetchone() == (1,)


def test_scalar_partner_limits_owners_of_a_label_only_at_the_named_path() -> None:
    model = catalog(inverse_type="S.Item", delete='<OnDelete Action="Cascade"/>')
    sql, report = compile_model(model, model.relationships())
    home, work = sorted(
        report["complex_navigations"]["Catalog.Links.Label"]["locations"],
        key=lambda loc: loc["property"],
    )
    assert "on_delete" not in home  # The entity partner declares the cascade.
    assert "on_delete" not in work
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Label VALUES (1),(2)")
        insert = """INSERT INTO Item
            (Id, Home__present, Home__Links__present, Home__Links__LabelId,
             Work__present, Work__Links__present, Work__Links__LabelId) VALUES (?,1,1,?,1,1,?)"""
        db.execute(insert, (1, 1, 2))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (2, 1, 2))
        db.execute(insert, (2, None, 2))
        db.execute("DELETE FROM Label WHERE Id=1")
        assert db.execute("SELECT Id FROM Item").fetchall() == [(2,)]


@pytest.mark.parametrize(
    ("partner", "message"),
    [
        ("Home/Links/Label/Items", "cannot traverse navigation"),
        ("Home/Links/LabelId", "must end in a navigation"),
        ("Id/Label", "cannot traverse scalar"),
        ("Home/Missing/Label", "unknown navigation property or path member"),
        ("Home/Links/S.Address/Label", "invalid type cast"),
    ],
)
def test_invalid_partner_path_identifies_the_broken_segment(partner: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        catalog(partner=partner).relationships()


def test_collection_partner_reports_item_identity_requirement() -> None:
    with pytest.raises(ValueError, match="collection-item identity"):
        catalog(home_type="Collection(S.Address)").relationships()


def test_one_sided_set_binding_does_not_assume_an_inverse_binding() -> None:
    container = """<EntityContainer Name="Service">
        <EntitySet Name="Labels" EntityType="S.Label">
          <NavigationPropertyBinding Path="Items" Target="Local"/>
        </EntitySet>
        <EntitySet Name="Local" EntityType="S.Item"/><EntitySet Name="Remote" EntityType="S.Item"/>
    </EntityContainer>"""
    model = catalog(container=container)
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    assert set(relation["set_bindings"]) == {"principal"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Label VALUES (1)")
        insert = """INSERT INTO Item ("@set",Id,Home__present,Home__Links__present,Home__Links__LabelId)
                    VALUES (?,1,1,1,1)"""
        db.execute(insert, ("Catalog.Service/Local",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("Catalog.Service/Remote",))


def test_complex_containment_partner_checks_owner_presence_and_scope() -> None:
    model = catalog(many=True, inverse_type="S.Item", containment=True)
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    target = report["containment_targets"]["Catalog.Links.Label"]
    home, work = sorted(target["locations"], key=lambda loc: loc["property"])
    assert home["scope_binding"]["table"] != work["scope_binding"]["table"]
    assert home["sql_columns"] == relation["sql_columns"]
    ((owner, _),) = home["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (9),(10)")
        insert = f'INSERT INTO Label ("@set", Id, {q(owner)}) VALUES (?,?,?)'
        scope = "Items(9)/Home/Links/Label"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (scope, 1, 9))
        db.execute("UPDATE Item SET Home__present=1, Home__Links__present=1")
        db.execute(insert, (scope, 1, 9))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (scope, 2, 10))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
