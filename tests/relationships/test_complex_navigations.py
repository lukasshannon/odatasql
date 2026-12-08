"""Store shared entity references on complex values and their collection items."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.columns import q


def catalog(
    navigation: str,
    *,
    properties: str = '<Property Name="Links" Type="S.Links"/>',
    container: str = "",
) -> Model:
    return Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" Alias="S" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <ComplexType Name="References"><Property Name="Code" Type="Edm.String"/>{navigation}</ComplexType>
        <ComplexType Name="Links" BaseType="S.References"/>
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
        <EntityType Name="Label"><Key><PropertyRef Name="Name"/><PropertyRef Name="Region"/></Key>
        <Property Name="Name" Type="Edm.String" Nullable="false"/>
        <Property Name="Region" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="SpecialLabel" BaseType="S.Label"/>
        {container}</Schema></edmx:DataServices></edmx:Edmx>"""
    )


@pytest.mark.parametrize("required", [False, True])
def test_scalar_reference_shares_target_and_obeys_complex_presence(required: bool) -> None:
    nullable = "false" if required else "true"
    nav = f'<NavigationProperty Name="Label" Type="S.Label" Nullable="{nullable}" ContainsTarget="false"><ReferentialConstraint Property="Code" ReferencedProperty="Name"/></NavigationProperty>'
    model = catalog(nav)
    sql, report = compile_model(model, model.relationships())
    target = report["complex_navigations"]["Catalog.References.Label"]
    (location,) = target["locations"]
    assert (target["table"], location["property"], location["foreign_key_on"]) == (
        "Label",
        "Links/Label",
        "owner",
    )
    assert "containment_targets" not in report
    assert "set_column" not in report["entities"]["Catalog.Label"]
    columns = {target: q(source) for source, target in location["sql_columns"]}
    assert columns["Name"] == q("Links__Code")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Label (Name,Region) VALUES ('sale',4)")
        db.execute("INSERT INTO Item (Id) VALUES (1),(2)")
        assign = f'UPDATE Item SET {columns["Name"]}=\'sale\', {columns["Region"]}=4'
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(assign)
        if required:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Item SET Links__present=1")
        db.execute(assign + ", Links__present=1")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f'UPDATE Item SET {columns["Region"]}=5 WHERE Id=1')
        db.execute("DELETE FROM Item")
        assert db.execute("SELECT Name,Region FROM Label").fetchall() == [("sale", 4)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_collection_links_share_targets_and_distinguish_item_rows() -> None:
    model = catalog(
        '<NavigationProperty Name="Labels" Type="Collection(S.Label)"/>',
        properties='<Property Name="Groups" Type="Collection(S.Links)" Nullable="true"/>',
    )
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["complex_navigations"]["Catalog.References.Labels"]["locations"]
    assert loc["owner_table"] == "Item__Groups"
    owner = {dest: q(source) for source, dest in loc["owner_columns"]}
    target = {dest: q(source) for source, dest in loc["target_columns"]}
    table = q(loc["link_table"])
    insert = f'INSERT INTO {table} ({owner["owner__Id"]},{owner["ordinal"]},{target["Name"]},{target["Region"]}) VALUES (1,?,?,4)'
    rows = dict(PropertyMappings(model, report).groups())["Catalog.Item"]
    (row,) = [r for r in rows if r.source == "Groups[]/Labels"]
    for col, end in loc["owner_columns"]:
        assert (loc["link_table"], col) in row.targets and ("Item__Groups", end) in row.targets
    for col, end in loc["target_columns"]:
        assert (loc["link_table"], col) in row.targets and ("Label", end) in row.targets
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id) VALUES (1)")
        db.execute(
            "INSERT INTO Item__Groups (owner__Id,ordinal,value__present) VALUES (1,0,0),(1,1,1)"
        )
        db.execute("INSERT INTO Label (Name,Region) VALUES ('sale',4),('new',4)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (0, "sale"))
        db.execute("UPDATE Item__Groups SET value__present=1 WHERE ordinal=0")
        db.executemany(insert, [(0, "sale"), (1, "sale"), (1, "new")])
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (1, "sale"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (1, "unknown"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item__Groups SET value__present=0 WHERE ordinal=1")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cascade_from_a_complex_item_deletes_the_related_subtype_and_root() -> None:
    nav = '<NavigationProperty Name="Labels" Type="Collection(S.SpecialLabel)"><OnDelete Action="Cascade"/></NavigationProperty>'
    model = catalog(
        nav, properties='<Property Name="Groups" Type="Collection(S.Links)" Nullable="false"/>'
    )
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["complex_navigations"]["Catalog.References.Labels"]["locations"]
    assert loc["on_delete"] == "Cascade"
    assert report["required_pragmas"]["recursive_triggers"] == 1
    fields = ", ".join(q(col) for col, _ in [*loc["owner_columns"], *loc["target_columns"]])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (1)")
        db.execute("INSERT INTO Item__Groups (owner__Id,ordinal) VALUES (1,0)")
        db.execute("INSERT INTO Label VALUES ('sale',4),('keep',4)")
        db.execute("INSERT INTO SpecialLabel VALUES ('sale',4)")
        db.execute(f'INSERT INTO {q(loc["link_table"])} ({fields}) VALUES (1,0,\'sale\',4)')
        db.execute("DELETE FROM Item WHERE Id=1")
        assert db.execute("SELECT Name FROM Label").fetchall() == [("keep",)]
        assert db.execute("SELECT count(*) FROM SpecialLabel").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("many", [True, False], ids=["link-table", "scalar-fk"])
def test_item_navigation_enforces_a_named_target_per_source_set(many: bool) -> None:
    target_type = "Collection(S.Label)" if many else "S.Label"
    model = catalog(
        f'<NavigationProperty Name="Related" Type="{target_type}"/>',
        properties='<Property Name="Groups" Type="Collection(S.Links)" Nullable="false"/>',
        container="""<EntityContainer Name="Service">
            <EntitySet Name="Current" EntityType="S.Item"><NavigationPropertyBinding Path="Groups/Related" Target="Active"/></EntitySet>
            <EntitySet Name="History" EntityType="S.Item"><NavigationPropertyBinding Path="Groups/Related" Target="Archived"/></EntitySet>
            <EntitySet Name="Active" EntityType="S.Label"/><EntitySet Name="Archived" EntityType="S.Label"/>
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["complex_navigations"]["Catalog.References.Related"]["locations"]
    assert loc["source_path"] == "Groups/Related"
    current, history, active, archived = (
        "Catalog.Service/" + name for name in ("Current", "History", "Active", "Archived")
    )
    assert loc["set_bindings"] == {current: [active], history: [archived]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for origin in (current, history):
            db.execute('INSERT INTO Item ("@set",Id) VALUES (?,1)', (origin,))
            db.execute(
                'INSERT INTO Item__Groups ("owner__@set",owner__Id,ordinal) VALUES (?,1,0)',
                (origin,),
            )
        for origin in (active, archived):
            db.execute('INSERT INTO Label ("@set",Name,Region) VALUES (?, ?, 1)', (origin, "sale"))
        if many:
            owner = {dest: q(col) for col, dest in loc["owner_columns"]}
            target = {dest: q(col) for col, dest in loc["target_columns"]}
            statement = f"""INSERT INTO {q(loc["link_table"])}
                ({target["@set"]},{target["Name"]},{target["Region"]},{owner["owner__@set"]},{owner["owner__Id"]},{owner["ordinal"]})
                VALUES (?,'sale',1,?,1,0)"""
        else:
            target = {dest: q(col) for col, dest in loc["sql_columns"]}
            statement = f"""UPDATE Item__Groups SET {target["@set"]}=?, {target["Name"]}='sale', {target["Region"]}=1
                WHERE "owner__@set"=?"""
        for target_origin, source_origin in ((archived, current), (active, history)):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(statement, (target_origin, source_origin))
        db.execute(statement, (active, current))
        db.execute(statement, (archived, history))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_specialized_complex_binding_keeps_the_unconditional_check_open() -> None:
    container = """<EntityContainer Name="Service"><EntitySet Name="Items" EntityType="S.Item">
      <NavigationPropertyBinding Path="Links/Label" Target="Default"/>
      <NavigationPropertyBinding Path="Links/Label/S.SpecialLabel" Target="Special"/>
      </EntitySet><EntitySet Name="Default" EntityType="S.Label"/>
      <EntitySet Name="Special" EntityType="S.SpecialLabel"/></EntityContainer>"""
    model = catalog('<NavigationProperty Name="Label" Type="S.Label"/>', container=container)
    _, report = compile_model(model, model.relationships())
    (loc,) = report["complex_navigations"]["Catalog.References.Label"]["locations"]
    assert "set_bindings" not in loc
    paths = report["entity_containers"]["Catalog.Service"]["resources"]["Items"]["path_bindings"]
    assert set(paths) == {"Links/Label", "Links/Label/Catalog.SpecialLabel"}


def test_ordinary_and_containment_navigations_share_a_target_type() -> None:
    fields = (
        '<NavigationProperty Name="Owned" Type="Collection(S.Label)" ContainsTarget="true"/>'
        '<NavigationProperty Name="Other" Type="S.Label"/>'
    )
    model = catalog(fields)
    sql, report = compile_model(model, model.relationships())
    (owned,) = report["containment_targets"]["Catalog.References.Owned"]["locations"]
    (ordinary,) = report["complex_navigations"]["Catalog.References.Other"]["locations"]
    ((owner_key, _),) = owned["sql_columns"]
    reference = {target: q(source) for source, target in ordinary["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item (Id,Links__present) VALUES (1,1),(2,1)")
        db.execute(
            f'INSERT INTO Label ("@set",Name,Region,{q(owner_key)}) VALUES (?,?,4,1)',
            ("Items(1)/Links/Owned", "sale"),
        )
        db.execute(
            f'UPDATE Item SET {reference["@set"]}=?, {reference["Name"]}=?, {reference["Region"]}=4',
            ("Items(1)/Links/Owned", "sale"),
        )
        db.execute("DELETE FROM Item WHERE Id=2")
        assert db.execute("SELECT Name FROM Label").fetchall() == [("sale",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unknown_complex_navigation_target_reports_the_declaration() -> None:
    model = catalog('<NavigationProperty Name="Label" Type="Collection(S.Missing)"/>')
    with pytest.raises(ValueError, match="Catalog.References.Label.*Catalog.Missing"):
        compile_model(model, model.relationships())
