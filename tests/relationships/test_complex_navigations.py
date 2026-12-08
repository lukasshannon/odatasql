"""Store shared entity references on complex values and their collection items."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.columns import q


def insert(db: sqlite3.Connection, table: str, row: dict) -> None:
    fields = ", ".join(map(q, row))
    parameters = ", ".join("?" for _ in row)
    db.execute(f"INSERT INTO {q(table)} ({fields}) VALUES ({parameters})", tuple(row.values()))


def catalog(
    navigation: str,
    *,
    properties: str = '<Property Name="Links" Type="S.Links"/>',
    container: str = "",
    reference_facets: str = "",
    label_properties: str = "",
) -> Model:
    return Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" Alias="S" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <ComplexType Name="References"{reference_facets}><Property Name="Code" Type="Edm.String"/>{navigation}</ComplexType>
        <ComplexType Name="Links" BaseType="S.References"/>
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
        <EntityType Name="Label"><Key><PropertyRef Name="Name"/><PropertyRef Name="Region"/></Key>
        <Property Name="Name" Type="Edm.String" Nullable="false"/>
        <Property Name="Region" Type="Edm.Int32" Nullable="false"/>{label_properties}</EntityType>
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


def test_terminal_cast_refines_a_navigation_through_a_complex_value() -> None:
    container = """<EntityContainer Name="Service"><EntitySet Name="Items" EntityType="S.Item">
      <NavigationPropertyBinding Path="Links/Label" Target="Default"/>
      <NavigationPropertyBinding Path="Links/Label/S.SpecialLabel" Target="Special"/>
      </EntitySet><EntitySet Name="Default" EntityType="S.Label"/>
      <EntitySet Name="Special" EntityType="S.SpecialLabel"/></EntityContainer>"""
    model = catalog('<NavigationProperty Name="Label" Type="S.Label"/>', container=container)
    sql, report = compile_model(model, model.relationships())
    (loc,) = report["complex_navigations"]["Catalog.References.Label"]["locations"]
    assert "set_bindings" not in loc
    paths = report["entity_containers"]["Catalog.Service"]["resources"]["Items"]["path_bindings"]
    assert set(paths) == {"Links/Label", "Links/Label/Catalog.SpecialLabel"}

    scope = report["entities"]["Catalog.Label"]["set_column"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            for name in ("Default", "Special"):
                key = {scope: "Catalog.Service/" + name, "Name": "SameKey", "Region": 3}
                insert(db, "Label", key)
                insert(db, "SpecialLabel", key)
            target = {child: key[parent] for child, parent in loc["sql_columns"]}
            insert(db, "Item", {"Id": 1, "Links__present": 1, **target})
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            wrong_scope = next(child for child, parent in loc["sql_columns"] if parent == scope)
            db.execute(f"UPDATE Item SET {q(wrong_scope)} = 'Catalog.Service/Default'")


@pytest.mark.parametrize("complex_collection", [False, True])
@pytest.mark.parametrize("navigation_collection", [False, True])
def test_complex_source_cast_selects_the_most_specific_set(
    complex_collection: bool, navigation_collection: bool
) -> None:
    container = """<EntityContainer Name="Service"><EntitySet Name="Items" EntityType="S.Item">
      <NavigationPropertyBinding Path="Links/Label" Target="Default"/>
      <NavigationPropertyBinding Path="Links/S.Links/Label" Target="Special"/>
      <NavigationPropertyBinding Path="Links/S.PriorityLinks/Label" Target="Priority"/>
      </EntitySet><EntitySet Name="Default" EntityType="S.Label"/>
      <EntitySet Name="Special" EntityType="S.Label"/>
      <EntitySet Name="Priority" EntityType="S.Label"/></EntityContainer>"""
    complex_type = "Collection(S.References)" if complex_collection else "S.References"
    target_type = "Collection(S.Label)" if navigation_collection else "S.Label"
    model = catalog(
        f'<NavigationProperty Name="Label" Type="{target_type}"/>',
        properties=f'<Property Name="Links" Type="{complex_type}"/>',
        container='<ComplexType Name="PriorityLinks" BaseType="S.Links"/>' + container,
    )
    sql, report = compile_model(model, model.relationships())
    (value,) = report["structured_properties"]
    marker = value["type_column"]
    assert value["default_type"] == "Catalog.References"
    assert set(value["type_values"]) == {
        "Catalog.References",
        "Catalog.Links",
        "Catalog.PriorityLinks",
    }
    (location,) = report["complex_navigations"]["Catalog.References.Label"]["locations"]
    enforced = {
        feature["target"]: feature["status"]
        for feature in report["coverage"]["features"]
        if feature["kind"] == "binding"
    }
    assert enforced == {
        "Catalog.Service/Items/" + path: "sqlite_enforced"
        for path in ("Links/Label", "Links/S.Links/Label", "Links/S.PriorityLinks/Label")
    }

    label = report["entities"]["Catalog.Label"]
    scope = label["set_column"]

    def write_reference(
        db: sqlite3.Connection, item: int, runtime_type: str | None, set_name: str
    ) -> None:
        owner: dict[str, int | str | None] = {"Id": item}
        complex_row: dict[str, int | str | None] = {marker: runtime_type}
        if presence := value.get("presence_column"):
            complex_row[presence] = 1
        if complex_collection:
            insert(db, "Item", owner)
            (collection,) = report["collections"]
            owner = {child: owner[parent] for child, parent in collection["owner_reference"]}
            owner[collection["position"]] = 0
        owner.update(complex_row)
        target = {scope: "Catalog.Service/" + set_name, "Name": "SameKey", "Region": 3}
        if navigation_collection:
            insert(db, location["owner_table"], owner)
            row = {edge: owner[key] for edge, key in location["owner_columns"]}
            row.update({edge: target[key] for edge, key in location["target_columns"]})
            insert(db, location["link_table"], row)
        else:
            owner.update({col: target[key] for col, key in location["sql_columns"]})
            insert(db, location["owner_table"], owner)

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        if not complex_collection and not navigation_collection:
            db.row_factory = sqlite3.Row
            html = schema_html(db, model, report)
            db.row_factory = None
            assert "Store the qualified runtime type" in html
            assert "Links/S.PriorityLinks/Label" in html
        with db:
            for target in ("Default", "Special", "Priority"):
                insert(
                    db,
                    label["table"],
                    {scope: "Catalog.Service/" + target, "Name": "SameKey", "Region": 3},
                )
            write_reference(db, 1, None, "Default")
            write_reference(db, 2, "Catalog.Links", "Special")
            write_reference(db, 3, "Catalog.PriorityLinks", "Priority")
        for item, typ, target in (
            (4, None, "Special"),
            (5, "Catalog.Links", "Default"),
            (6, "Catalog.PriorityLinks", "Special"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
                write_reference(db, item, typ, target)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db:
            write_reference(db, 7, "Catalog.Missing", "Default")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            owner_id = report["collections"][0]["owner_columns"][0] if complex_collection else "Id"
            db.execute(
                f"UPDATE {q(location['owner_table'])} SET {q(marker)} = ? WHERE {q(owner_id)} = 3",
                ("Catalog.Links",),
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("abstract", [False, True])
@pytest.mark.parametrize("nested_collection", [False, True])
def test_cast_reaches_a_navigation_declared_on_a_complex_subtype(
    nested_collection: bool, abstract: bool
) -> None:
    middle = "Collection(S.Envelope)" if nested_collection else "S.Envelope"
    model = catalog(
        "",
        reference_facets=' Abstract="true"' if abstract else "",
        properties=f'<Property Name="Details" Type="{middle}" Nullable="false"/>',
        container="""
        <ComplexType Name="Envelope">
          <Property Name="Inner" Type="S.References" Nullable="false"/>
        </ComplexType>
        <ComplexType Name="Unlinked" BaseType="S.References"/>
        <ComplexType Name="Linked" BaseType="S.References">
          <NavigationProperty Name="Label" Type="S.Label" Nullable="false"/>
        </ComplexType>
        <EntityContainer Name="Service">
          <EntitySet Name="Items" EntityType="S.Item">
            <NavigationPropertyBinding Path="Details/Inner/S.Linked/Label" Target="Preferred"/>
          </EntitySet>
          <EntitySet Name="Preferred" EntityType="S.Label"/>
          <EntitySet Name="Other" EntityType="S.Label"/>
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (rule,) = report["path_binding_enforcement"]
    assert rule["declared_path"] == "Details/Inner/S.Linked/Label"
    (loc,) = report["complex_navigations"]["Catalog.Linked.Label"]["locations"]
    (value,) = [value for value in report["structured_properties"] if "type_column" in value]
    label = report["entities"]["Catalog.Label"]

    def write(db: sqlite3.Connection, item: int, runtime_type: str | None, target: dict) -> None:
        owner: dict[str, int | str | None] = {"Id": item}
        if nested_collection:
            insert(db, "Item", owner)
            (collection,) = report["collections"]
            owner = {child: owner[parent] for child, parent in collection["owner_reference"]}
            owner[collection["position"]] = 0
        owner[value["type_column"]] = runtime_type
        owner.update(
            {child: target[parent] for child, parent in loc["sql_columns"] if parent in target}
        )
        insert(db, loc["owner_table"], owner)

    preferred = {label["set_column"]: "Catalog.Service/Preferred", "Name": "SameKey", "Region": 3}
    other = {**preferred, label["set_column"]: "Catalog.Service/Other"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(db, label["table"], preferred)
            insert(db, label["table"], other)
            write(db, 1, "Catalog.Linked", preferred)
            write(db, 2, "Catalog.Unlinked" if abstract else None, {})
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            write(db, 3, "Catalog.Linked", other)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db:
            write(db, 4, None, preferred)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db:
            write(db, 5, "Catalog.Linked", {})
        if abstract:
            assert value["default_type"] is None
            for typ in (None, "Catalog.References"):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db:
                    write(db, 6, typ, {})


def test_cast_on_collection_owner_is_rechecked_after_owner_type_change() -> None:
    model = catalog(
        '<NavigationProperty Name="Label" Type="S.Label"/>',
        properties='<Property Name="Outer" Type="S.Envelope" Nullable="false"/>',
        container="""
        <ComplexType Name="Envelope">
          <Property Name="Entries" Type="Collection(S.References)"/>
        </ComplexType>
        <ComplexType Name="SpecialEnvelope" BaseType="S.Envelope"/>
        <EntityContainer Name="Service">
          <EntitySet Name="Items" EntityType="S.Item">
            <NavigationPropertyBinding Path="Outer/Entries/Label" Target="Default"/>
            <NavigationPropertyBinding Path="Outer/S.SpecialEnvelope/Entries/Label" Target="Special"/>
          </EntitySet>
          <EntitySet Name="Default" EntityType="S.Label"/>
          <EntitySet Name="Special" EntityType="S.Label"/>
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (outer,) = [value for value in report["structured_properties"] if "type_column" in value]
    (items,) = report["collections"]
    (loc,) = report["complex_navigations"]["Catalog.References.Label"]["locations"]
    scope = report["entities"]["Catalog.Label"]["set_column"]
    default = {scope: "Catalog.Service/Default", "Name": "SameKey", "Region": 3}
    special = {**default, scope: "Catalog.Service/Special"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(db, "Label", default)
            insert(db, "Label", special)
            insert(db, "Item", {"Id": 1, outer["type_column"]: "Catalog.SpecialEnvelope"})
            entry = {column: 1 for column in items["owner_columns"]}
            entry[items["position"]] = 0
            if "presence_column" in loc and loc["presence_column"]:
                entry[loc["presence_column"]] = 1
            entry.update({child: special[parent] for child, parent in loc["sql_columns"]})
            insert(db, loc["owner_table"], entry)
        demote = f"UPDATE Item SET {q(outer['type_column'])} = NULL WHERE Id = 1"
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(demote)
        child_scope = next(child for child, parent in loc["sql_columns"] if parent == scope)
        with db:
            db.execute(demote)
            db.execute(
                f"UPDATE {q(loc['owner_table'])} SET {q(child_scope)} = ?", (default[scope],)
            )


@pytest.mark.parametrize("owner_collection", [False, True])
@pytest.mark.parametrize("branch_collection", [False, True])
def test_binding_through_a_property_declared_on_a_complex_subtype(
    owner_collection: bool, branch_collection: bool
) -> None:
    details_type = "Collection(S.Descriptor)" if owner_collection else "S.Descriptor"
    branch_type = "Collection(S.References)" if branch_collection else "S.References"
    model = catalog(
        '<NavigationProperty Name="Label" Type="S.Label" Nullable="false"/>',
        properties=f'<Property Name="Details" Type="{details_type}" Nullable="false"/>',
        container=f"""
        <ComplexType Name="Descriptor"/>
        <ComplexType Name="WithLabels" BaseType="S.Descriptor">
          <Property Name="Branch" Type="{branch_type}"/>
        </ComplexType>
        <ComplexType Name="Priority" BaseType="S.WithLabels"/>
        <EntityContainer Name="Service">
          <EntitySet Name="Items" EntityType="S.Item">
            <NavigationPropertyBinding Path="Details/S.WithLabels/Branch/Label" Target="Ordinary"/>
            <NavigationPropertyBinding Path="Details/S.Priority/Branch/Label" Target="Preferred"/>
          </EntitySet>
          <EntitySet Name="Ordinary" EntityType="S.Label"/>
          <EntitySet Name="Preferred" EntityType="S.Label"/>
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (details,) = [
        value for value in report["structured_properties"] if "subtype_properties" in value
    ]
    (branch,) = details["subtype_properties"]
    assert branch["declaring_type"] == "Catalog.WithLabels"
    assert branch["path"].endswith("/Catalog.WithLabels/Branch")
    assert {entry["declared_path"] for entry in report["path_binding_enforcement"]} == {
        "Details/S.WithLabels/Branch/Label",
        "Details/S.Priority/Branch/Label",
    }
    assert any(
        entry["target"] == "Catalog.WithLabels/Branch" and entry["status"] == "mapped"
        for entry in report["coverage"]["features"]
    )
    (location,) = report["complex_navigations"]["Catalog.References.Label"]["locations"]

    def child_row(layout: dict, owner: dict) -> dict:
        row = {
            source: owner[parent] for source, parent in layout["owner_reference"] if parent in owner
        }
        row[layout["position"]] = 0
        return row

    label = report["entities"]["Catalog.Label"]
    ordinary = {label["set_column"]: "Catalog.Service/Ordinary", "Name": "Shared", "Region": 1}
    preferred = {**ordinary, label["set_column"]: "Catalog.Service/Preferred"}

    def write(db: sqlite3.Connection, key: int, typ: str | None, target: dict | None) -> None:
        owner: dict = {"Id": key}
        if owner_collection:
            insert(db, "Item", owner)
            owner = child_row(report["collections"][0], owner)
        owner[details["type_column"]] = typ
        if branch_collection:
            insert(db, details["owner_table"], owner)
            if target is None:
                return
            owner = child_row(report["collections"][-1], owner)
        if target is not None:
            if presence := location.get("presence_column"):
                owner[presence] = 1
            owner.update({child: target[parent] for child, parent in location["sql_columns"]})
        insert(db, location["owner_table"], owner)

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
        assert "Available on Catalog.WithLabels and its subtypes." in html
        with db:
            insert(db, label["table"], ordinary)
            insert(db, label["table"], preferred)
            write(db, 1, "Catalog.WithLabels", ordinary)
            write(db, 2, "Catalog.Priority", preferred)
            write(db, 3, None, None)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            write(db, 4, "Catalog.Priority", ordinary)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            write(db, 5, "Catalog.WithLabels", preferred)
        with (
            pytest.raises(
                sqlite3.IntegrityError, match="FOREIGN KEY" if branch_collection else "CHECK"
            ),
            db,
        ):
            write(db, 6, None, ordinary)
        with pytest.raises(sqlite3.IntegrityError), db:
            marker = q(details["type_column"])
            db.execute(
                f"UPDATE {q(details['owner_table'])} SET {marker} = NULL WHERE {marker} = ?",
                ("Catalog.Priority",),
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("collection", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("nullable", [False, True])
def test_complex_subtype_navigation_enforces_declared_key_and_target_set(
    collection: bool, scoped: bool, nullable: bool
) -> None:
    value_type = "Collection(S.Base)" if collection else "S.Base"
    field_nullable = "true" if nullable else "false"
    other_set = '<EntitySet Name="Other" EntityType="S.Label"/>' if scoped else ""
    model = catalog(
        "",
        label_properties='<Property Name="Qualifier" Type="Edm.String"/>',
        properties=f'<Property Name="Details" Type="{value_type}" Nullable="false"/>',
        container=f"""
        <ComplexType Name="Base">
          <Property Name="Code" Type="Edm.String" Nullable="{field_nullable}"/>
          <Property Name="Qualifier" Type="Edm.String"/>
        </ComplexType>
        <ComplexType Name="KeyPart"><Property Name="Region" Type="Edm.Int32" Nullable="{field_nullable}"/></ComplexType>
        <ComplexType Name="Linked" BaseType="S.Base">
          <Property Name="KeyPart" Type="S.KeyPart" Nullable="false"/>
          <NavigationProperty Name="Label" Type="S.Label" Nullable="{field_nullable}">
            <ReferentialConstraint Property="Code" ReferencedProperty="Name"/>
            <ReferentialConstraint Property="KeyPart/Region" ReferencedProperty="Region"/>
            <ReferentialConstraint Property="Qualifier" ReferencedProperty="Qualifier"/>
          </NavigationProperty>
        </ComplexType>
        <EntityContainer Name="Service">
          <EntitySet Name="Items" EntityType="S.Item">
            <NavigationPropertyBinding Path="Details/S.Linked/Label" Target="Preferred"/>
          </EntitySet>
          <EntitySet Name="Preferred" EntityType="S.Label"/>{other_set}
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (rule,) = report["path_binding_enforcement"]
    assert rule["declared_path"] == "Details/S.Linked/Label"
    (location,) = report["complex_navigations"]["Catalog.Linked.Label"]["locations"]
    (details,) = [value for value in report["structured_properties"] if "type_column" in value]
    (property_,) = details["subtype_properties"]
    owner_table = details["owner_table"]
    properties = (
        report["collections"][0]["item_properties"]
        if collection
        else report["entities"]["Catalog.Item"]["properties"]
    )
    code_column = properties[f"{details['property']}/Code"]["column"]
    region_column = properties[f"{property_['path']}/Region"]["column"]
    qualifier_column = properties[f"{details['property']}/Qualifier"]["column"]
    pairs = dict(location["sql_columns"])
    assert pairs[code_column] == "Name"
    assert pairs[region_column] == "Region"
    assert any(
        entry["target"] == "Catalog.Linked/Label" and entry["status"] == "mapped"
        for entry in report["coverage"]["features"]
    )

    assert location["value_constraints"] == [
        {
            "dependent": f"{details['property']}/Qualifier",
            "principal": "Qualifier",
            "columns": [qualifier_column, "Qualifier"],
        }
    ]
    label = report["entities"]["Catalog.Label"]
    scope = label.get("set_column")
    preferred = {scope: "Catalog.Service/Preferred"} if scoped else {}

    def write(
        db: sqlite3.Connection,
        key: int,
        runtime: str | None,
        code: str | None,
        region: int | None,
        origin: str = "Preferred",
        qualifier: str = "match",
    ) -> None:
        owner = {"Id": key}
        if collection:
            insert(db, "Item", owner)
            (layout,) = report["collections"]
            owner = {source: owner[parent] for source, parent in layout["owner_reference"]}
            owner[layout["position"]] = 0
        values = {
            **owner,
            details["type_column"]: runtime,
            code_column: code,
            region_column: region,
            qualifier_column: qualifier,
        }
        if scope and runtime and region is not None:
            values[next(child for child, parent in pairs.items() if parent == scope)] = (
                "Catalog.Service/" + origin
            )
        insert(db, owner_table, values)

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(
                db,
                label["table"],
                {**preferred, "Name": "Shared", "Region": 7, "Qualifier": "match"},
            )
            insert(
                db,
                label["table"],
                {**preferred, "Name": "OtherCode", "Region": 8, "Qualifier": "match"},
            )
            if scoped:
                insert(
                    db,
                    label["table"],
                    {
                        scope: "Catalog.Service/Other",
                        "Name": "Shared",
                        "Region": 7,
                        "Qualifier": "match",
                    },
                )
            # A base value can use Code even when it is not a key in the target table.
            write(db, 1, None, "LocalOnly", None, qualifier="local")
            write(db, 2, "Catalog.Linked", "Shared", 7)
            if nullable:
                write(db, 7, "Catalog.Linked", None, None)
        if scoped:
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
                write(db, 3, "Catalog.Linked", "Shared", 7, "Other")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            write(db, 4, "Catalog.Linked", "Shared", 8)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db:
            write(db, 5, None, "Shared", 7)
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            write(db, 6, "Catalog.Linked", "Shared", 7, qualifier="wrong")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(
                f"UPDATE {q(owner_table)} SET {q(code_column)} = 'LocalOnly'"
                f" WHERE {q(details['type_column'])} = 'Catalog.Linked' AND {q(code_column)} = 'Shared'"
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_subtype_navigation_cascade_leaves_base_values_without_a_reference() -> None:
    model = catalog(
        "",
        properties='<Property Name="Details" Type="S.Base" Nullable="false"/>',
        container="""
        <ComplexType Name="Base">
          <Property Name="Code" Type="Edm.String" Nullable="false"/>
          <Property Name="Region" Type="Edm.Int32" Nullable="false"/>
        </ComplexType>
        <ComplexType Name="Linked" BaseType="S.Base">
          <NavigationProperty Name="Label" Type="S.Label" Nullable="false">
            <ReferentialConstraint Property="Code" ReferencedProperty="Name"/>
            <ReferentialConstraint Property="Region" ReferencedProperty="Region"/>
            <OnDelete Action="Cascade"/>
          </NavigationProperty>
        </ComplexType>
        <EntityContainer Name="Service">
          <EntitySet Name="Items" EntityType="S.Item">
            <NavigationPropertyBinding Path="Details/S.Linked/Label" Target="Labels"/>
          </EntitySet>
          <EntitySet Name="Labels" EntityType="S.Label"/>
        </EntityContainer>""",
    )
    sql, report = compile_model(model, model.relationships())
    (value,) = report["structured_properties"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(db, "Label", {"Name": "Shared", "Region": 7})
            insert(db, "Item", {"Id": 1, "Details__Code": "Shared", "Details__Region": 7})
            insert(
                db,
                "Item",
                {
                    "Id": 2,
                    "Details__Code": "Shared",
                    "Details__Region": 7,
                    value["type_column"]: "Catalog.Linked",
                },
            )
            db.execute("DELETE FROM Item WHERE Id = 1")
            assert db.execute("SELECT Name FROM Label").fetchall() == [("Shared",)]
            db.execute("DELETE FROM Item WHERE Id = 2")
            assert db.execute("SELECT Name FROM Label").fetchall() == []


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
