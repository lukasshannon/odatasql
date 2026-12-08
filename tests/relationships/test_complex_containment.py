"""Store contained entities reached through complex properties and item rows."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.columns import q


def metadata(properties: str, navigation: str, *, version: str = "4.01") -> Model:
    return Model(
        f"""<edmx:Edmx Version="{version}" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
      <edmx:DataServices><Schema Namespace="Catalog" Alias="C" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <ComplexType Name="Group"><Property Name="Title" Type="Edm.String"/>{navigation}</ComplexType>
        <ComplexType Name="Detail" BaseType="C.Group"/>
        <ComplexType Name="Panel"><Property Name="Group" Type="C.Detail"/></ComplexType>
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
        <EntityType Name="Part"><Key><PropertyRef Name="Number"/></Key>
          <Property Name="Number" Type="Edm.Int32" Nullable="false"/></EntityType>
      </Schema></edmx:DataServices></edmx:Edmx>"""
    )


PARTS = '<NavigationProperty Name="Parts" Type="Collection(C.Part)" ContainsTarget="true"/>'


def test_reused_nested_complex_type_keeps_separate_owners_and_presence() -> None:
    model = metadata(
        '<Property Name="Left" Type="C.Detail"/><Property Name="Right" Type="C.Panel"/>', PARTS
    )
    sql, report = compile_model(model, model.relationships())
    target = report["containment_targets"]["Catalog.Group.Parts"]
    places = {loc["property"]: loc for loc in target["locations"]}
    assert set(places) == {"Left/Parts", "Right/Group/Parts"}
    left, right = places["Left/Parts"], places["Right/Group/Parts"]
    assert left["foreign_key_on"] == right["foreign_key_on"] == "target"

    def insert(loc: dict) -> str:
        ((source, target),) = loc["sql_columns"]
        assert target == "Id"
        return f'INSERT INTO Part ("@set", Number, {q(source)}) VALUES (?,1,1)'

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id, Left__present) VALUES (1,1)")
        db.execute(insert(left), ("Items(1)/Left/Parts",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert(right), ("Items(1)/Right/Group/Parts",))
        db.execute("UPDATE Item SET Right__present=1, Right__Group__present=1")
        db.execute(insert(right), ("Items(1)/Right/Group/Parts",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Left__present=0")
        assert db.execute("SELECT count(*) FROM Part").fetchone() == (2,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("required", [True, False])
def test_scalar_complex_navigation_respects_parent_presence(required: bool) -> None:
    nullable = "false" if required else "true"
    nav = f'<NavigationProperty Name="Part" Type="C.Part" ContainsTarget="true" Nullable="{nullable}"/>'
    model = metadata('<Property Name="Detail" Type="C.Detail"/>', nav)
    sql, report = compile_model(model, model.relationships())
    (location,) = report["containment_targets"]["Catalog.Group.Part"]["locations"]
    fields = {dest: q(source) for source, dest in location["sql_columns"]}
    assert location["foreign_key_on"] == "owner"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (1)")
        db.execute('INSERT INTO Part ("@set", Number) VALUES (?,2)', ("Items(1)/Detail/Part",))
        bind = f'{fields["@set"]}=?, {fields["Number"]}=2'
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE Item SET {bind}", ("Items(1)/Detail/Part",))
        if required:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Item SET Detail__present=1")
        else:
            db.execute("UPDATE Item SET Detail__present=1")
        db.execute(f"UPDATE Item SET Detail__present=1, {bind}", ("Items(1)/Detail/Part",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_complex_collection_contains_entities_per_item() -> None:
    model = metadata('<Property Name="Panels" Type="Collection(C.Panel)" Nullable="false"/>', PARTS)
    sql, report = compile_model(model, model.relationships())
    (location,) = report["containment_targets"]["Catalog.Group.Parts"]["locations"]
    assert location["owner_table"] == "Item__Panels"
    assert location["property"] == "value/Group/Parts"
    fields = {dest: q(source) for source, dest in location["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (1)")
        db.execute(
            "INSERT INTO Item__Panels (owner__Id, ordinal, value__Group__present) VALUES (1,0,1),(1,1,1)"
        )
        insert = f'INSERT INTO Part ("@set", Number, {fields["owner__Id"]}, {fields["ordinal"]}) VALUES (?,2,1,?)'
        db.execute(insert, ("first-item-link", 0))
        db.execute(insert, ("second-item-link", 1))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert.replace("?,2,", "?,3,"), ("first-item-link", 1))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_40_rejects_indirect_containment_in_a_complex_collection() -> None:
    model = metadata('<Property Name="Panels" Type="Collection(C.Panel)"/>', PARTS, version="4.0")
    with pytest.raises(ValueError, match="Catalog.Item/Panels.*4.0"):
        compile_model(model, model.relationships())


def test_recipe_shows_nested_navigation_and_both_sides_of_its_foreign_key() -> None:
    model = metadata('<Property Name="Panels" Type="Collection(C.Panel)" Nullable="false"/>', PARTS)
    _, report = compile_model(model, model.relationships())
    (location,) = report["containment_targets"]["Catalog.Group.Parts"]["locations"]
    rows = dict(PropertyMappings(model, report).groups())["Catalog.Item"]
    (navigation,) = [row for row in rows if row.source == "Panels[]/Group/Parts"]
    assert navigation.edm_type == "Collection(C.Part)"
    for source, target in location["sql_columns"]:
        assert ("Part", source) in navigation.targets
        assert ("Item__Panels", target) in navigation.targets
    binding = location["scope_binding"]
    assert (binding["table"], binding["scope_column"]) in navigation.targets


def test_complex_collection_cannot_contain_its_own_enclosing_entity() -> None:
    model = metadata(
        '<Property Name="Groups" Type="Collection(C.Group)" Nullable="false"/>',
        PARTS.replace("Collection(C.Part)", "Collection(C.Item)"),
    )
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["containment_targets"]["Catalog.Group.Parts"]["locations"]
    fields = {target: q(source) for source, target in loc["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Item ("@set", Id) VALUES (?,1), (?,1)', ("root", "leaf"))
        db.execute(
            'INSERT INTO Item__Groups ("owner__@set", owner__Id, ordinal) VALUES (?,1,0),(?,1,0)',
            ("root", "leaf"),
        )
        update = f'UPDATE Item SET {fields["owner__@set"]}=?, {fields["owner__Id"]}=1, {fields["ordinal"]}=0 WHERE "@set"=?'
        db.execute(update, ("root", "leaf"))
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(update, ("leaf", "root"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_complex_reference_uses_declared_field_and_restricts_partial_composite_keys() -> None:
    navigation = (
        '<Property Name="PartNo" Type="Edm.Int32"/>'
        '<NavigationProperty Name="Part" Type="C.Part" ContainsTarget="true">'
        '<ReferentialConstraint Property="PartNo" ReferencedProperty="Number"/>'
        "</NavigationProperty>"
    )
    model = metadata('<Property Name="Detail" Type="C.Group"/>', navigation)
    sql, report = compile_model(model, model.relationships())
    (location,) = report["containment_targets"]["Catalog.Group.Part"]["locations"]
    fields = {dest: q(source) for source, dest in location["sql_columns"]}
    assert fields["Number"] == q("Detail__PartNo")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Part ("@set", Number) VALUES (?,7)', ("Detail/Part",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Item (Id, Detail__present, Detail__PartNo) VALUES (1,1,7)")
        insert = f'INSERT INTO Item (Id, Detail__present, Detail__PartNo, {fields["@set"]}) VALUES (1,1,7,?)'
        db.execute(insert, ("Detail/Part",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_deleting_the_owner_cascades_to_a_contained_collection_when_declared() -> None:
    cascade = PARTS.replace("/>", '><OnDelete Action="Cascade"/></NavigationProperty>')
    model = metadata('<Property Name="Detail" Type="C.Detail" Nullable="false"/>', cascade)
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["containment_targets"]["Catalog.Group.Parts"]["locations"]
    assert loc["on_delete"] == "Cascade"
    ((owner_key, _),) = loc["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (1)")
        insert = f'INSERT INTO Part ("@set", Number, {q(owner_key)}) VALUES (?, 2, 1)'
        db.execute(insert, ("Items(1)/Detail/Parts",))
        db.execute("DELETE FROM Item")
        assert db.execute("SELECT count(*) FROM Part").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_structural_and_navigation_members_cannot_share_an_inherited_name() -> None:
    model = metadata(
        '<Property Name="Group" Type="C.Detail"/>', PARTS.replace('Name="Parts"', 'Name="Title"')
    )
    with pytest.raises(ValueError, match="Duplicate member: Item.Group/Title"):
        compile_model(model, model.relationships())
