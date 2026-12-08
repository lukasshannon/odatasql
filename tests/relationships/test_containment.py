"""Exercise contained identities through the compiler and actual SQLite writes."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q

CATALOG = """<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
  <edmx:DataServices><Schema Namespace="Shop" Alias="S" xmlns="http://docs.oasis-open.org/odata/ns/edm">
    <EntityType Name="Order"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Lines" Type="Collection(S.Line)" ContainsTarget="true">
        <OnDelete Action="Cascade"/>
      </NavigationProperty>
    </EntityType>
    <EntityType Name="Line"><Key><PropertyRef Name="Number"/></Key>
      <Property Name="Number" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityType Name="SpecialLine" BaseType="S.Line"/>
    <EntityType Name="Audit"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Line" Type="S.Line"/>
    </EntityType>
    <EntityContainer Name="Service"><EntitySet Name="Orders" EntityType="S.Order"/></EntityContainer>
  </Schema></edmx:DataServices></edmx:Edmx>"""


def test_contained_keys_and_incoming_foreign_keys_include_the_implicit_set() -> None:
    model = Model(CATALOG)
    sql, report = compile_model(model, model.relationships())
    target = report["containment_targets"]["Shop.Order.Lines"]
    assert (target["entity_type"], target["table"], target["set_column"]) == (
        "Shop.Line",
        "Line",
        "@set",
    )
    assert target["scope_binding"]["owner_columns"] == {"owner__Id": "Id"}
    assert report["entities"]["Shop.SpecialLine"]["set_column"] == "@set"
    relations = {rel["id"]: rel for rel in report["relationships"]}
    contained = relations["Shop.Order.Lines"]
    assert contained["multiplicities"] == ["0..1", "*"]
    ((owner_column, owner_key),) = contained["sql_columns"]
    assert owner_key == "Id"
    audit_columns = {parent: child for child, parent in relations["Shop.Audit.Line"]["sql_columns"]}
    first, second = "Orders(1)/Lines", "Orders(2)/Lines"

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1), (2)')
        insert = f'INSERT INTO Line ("@set", Number, {q(owner_column)}) VALUES (?, ?, ?)'
        db.execute(insert, (first, 1, 1))
        db.execute(insert, (second, 1, 2))
        db.execute('INSERT INTO SpecialLine ("@set", Number) VALUES (?, 1)', (second,))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, (first, 1, 1))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(insert, ("Orders(9)/Lines", 1, 9))

        audit = f'INSERT INTO Audit (Id, {q(audit_columns["@set"])}, {q(audit_columns["Number"])}) VALUES (1, ?, 1)'
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(audit, ("Orders(9)/Lines",))
        db.execute(audit, (second,))
        db.execute('DELETE FROM "Order" WHERE Id=1')
        assert db.execute('SELECT "@set", Number FROM Line').fetchall() == [(second, 1)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_complex_navigation_scopes_the_target_and_explicit_false_keeps_ordinary_identity() -> None:
    extra = '<ComplexType Name="Details"><NavigationProperty Name="Parts" Type="Collection(S.Line)" ContainsTarget="true"/></ComplexType>'
    xml = CATALOG.replace('ContainsTarget="true"', 'ContainsTarget="false"').replace(
        '<EntityType Name="Order">', extra + '<EntityType Name="Order">'
    )
    model = Model(xml)
    _, report = compile_model(model, model.relationships())
    assert set(report["containment_targets"]) == {"Shop.Details.Parts"}
    assert report["entities"]["Shop.Line"]["set_column"] == "@set"
    ordinary = Model(xml.replace('ContainsTarget="true"', 'ContainsTarget="false"'))
    _, report = compile_model(ordinary, ordinary.relationships())
    assert "containment_targets" not in report
    assert "set_column" not in report["entities"]["Shop.Line"]


def test_recursive_containment_carries_the_full_owner_identity() -> None:
    model = Model(CATALOG.replace("Collection(S.Line)", "Collection(S.Order)"))
    sql, report = compile_model(model, model.relationships())
    rel = next(r for r in report["relationships"] if r["id"] == "Shop.Order.Lines")
    parent = {target: child for child, target in rel["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" ("@set", Id) VALUES (?, 1)', ("Shop.Service/Orders",))
        insert = f'INSERT INTO "Order" ("@set", Id, {q(parent["@set"])}, {q(parent["Id"])}) VALUES (?, 1, ?, 1)'
        db.execute(insert, ("Orders(1)/Lines", "Shop.Service/Orders"))
        db.execute(insert, ("Orders(1)/Lines(1)/Lines", "Orders(1)/Lines"))
        db.execute('DELETE FROM "Order" WHERE "@set"=?', ("Orders(1)/Lines",))
        assert db.execute('SELECT "@set" FROM "Order"').fetchall() == [("Shop.Service/Orders",)]


def test_invalid_contains_target_flag_cannot_silently_generate_an_ordinary_key() -> None:
    model = Model(CATALOG.replace('ContainsTarget="true"', 'ContainsTarget="yes"'))
    with pytest.raises(ValueError, match="Shop.Order.Lines: ContainsTarget"):
        compile_model(model, model.relationships())


@pytest.mark.parametrize("owners", ["0..1", "*"])
def test_companion_index_respects_the_containment_owner_limit(owners: str) -> None:
    xml = CATALOG.replace(
        '<OnDelete Action="Cascade"/>',
        '<Annotation Term="Semantics.RelationshipId" String="OwnedLines"/>',
    ).replace('<NavigationProperty Name="Line" Type="S.Line"/>', "")
    model = Model(xml)
    index = {
        "relationships": [
            {
                "id": "OwnedLines",
                "principal": "order",
                "dependent": "line",
                "ends": [
                    {"role": "order", "type": "Shop.Order", "multiplicity": owners},
                    {"role": "line", "type": "Shop.Line", "multiplicity": "*"},
                ],
                "constraints": [],
            }
        ]
    }
    if owners == "*":
        with pytest.raises(ValueError, match="multiple containing owners"):
            model.relationships(index)
    else:
        _, report = compile_model(model, model.relationships(index))
        (rel,) = report["relationships"]
        assert rel["dependent"] == "Shop.Line"
        assert rel["sql_columns"] == [("OwnedLines_Id", "Id")]


def test_inverse_collection_cannot_give_a_contained_entity_multiple_owners() -> None:
    xml = CATALOG.replace(
        'ContainsTarget="true"', 'ContainsTarget="true" Partner="Orders"'
    ).replace(
        '<Property Name="Number" Type="Edm.Int32" Nullable="false"/>',
        '<Property Name="Number" Type="Edm.Int32" Nullable="false"/>'
        '<NavigationProperty Name="Orders" Type="Collection(S.Order)" Partner="Lines"/>',
    )
    with pytest.raises(
        ValueError, match="Shop.Line.Orders: a containment partner must be single-valued"
    ):
        Model(xml).relationships()


def test_containment_scope_cannot_be_rebound_or_detached_by_a_child_write() -> None:
    model = Model(CATALOG)
    sql, report = compile_model(model, model.relationships())
    relationship = next(r for r in report["relationships"] if r["id"] == "Shop.Order.Lines")
    owner = q(relationship["sql_columns"][0][0])
    binding = report["containment_targets"]["Shop.Order.Lines"]["scope_binding"]
    registry = q(binding["table"])
    insert = f'INSERT INTO Line ("@set", Number, {owner}) VALUES (?, ?, ?)'
    first, second = "Orders(1)/Lines", "Orders(2)/Lines"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1),(2)')
        db.execute(insert, (first, 7, 1))
        db.execute(insert, (first, 8, 1))
        for wrong in (2, None):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"UPDATE Line SET {owner}=? WHERE Number=7", (wrong,))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (first, 9, wrong))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert.replace("INSERT", "INSERT OR REPLACE"), (second, 7, 1))

        db.execute(f'UPDATE Line SET "@set"=?, {owner}=2 WHERE Number=7', (second,))
        db.execute("DELETE FROM Line WHERE Number=8")
        # The implicit set still belongs to its owner when it contains zero rows.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (first, 8, 2))
        assert db.execute(
            f'SELECT "@set", owner__Id FROM {registry} ORDER BY owner__Id'
        ).fetchall() == [(first, 1), (second, 2)]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f'DELETE FROM {registry} WHERE "@set"=?', (second,))
        db.execute('DELETE FROM "Order" WHERE Id=2')
        assert db.execute("SELECT count(*) FROM Line").fetchone() == (0,)
        assert db.execute(f'SELECT "@set" FROM {registry}').fetchall() == [(first,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_named_sets_and_separate_containment_navigations_keep_distinct_scopes() -> None:
    extra = '<NavigationProperty Name="Returns" Type="Collection(S.Line)" ContainsTarget="true"/>'
    xml = CATALOG.replace("</NavigationProperty>", "</NavigationProperty>" + extra, 1)
    xml = xml.replace(
        "</EntityContainer>", '<EntitySet Name="OtherLines" EntityType="S.Line"/></EntityContainer>'
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    links = {
        r["id"]: q(r["sql_columns"][0][0])
        for r in report["relationships"]
        if r["principal"] == "Shop.Order"
    }
    lines, returns = links["Shop.Order.Lines"], links["Shop.Order.Returns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1)')
        insert = f'INSERT INTO Line ("@set", Number, {lines}, {returns}) VALUES (?, ?, ?, ?)'
        db.execute(insert, ("Shop.Service/OtherLines", 1, None, None))
        for scope in ("Shop.Service/OtherLines", "Shop.Service/Orders"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (scope, 2, 1, None))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("both", 1, 1, 1))
        db.execute(insert, ("Orders(1)/Lines", 1, 1, None))
        db.execute(insert, ("Orders(1)/Returns", 1, None, 1))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("Orders(1)/Lines", 2, None, 1))
        assert db.execute("SELECT count(*) FROM Line").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_two_inherited_tables_cannot_claim_different_owners_for_one_child_scope() -> None:
    nav = '<NavigationProperty Name="Specials" Type="Collection(S.SpecialLine)" ContainsTarget="true"/>'
    model = Model(CATALOG.replace("</NavigationProperty>", "</NavigationProperty>" + nav, 1))
    sql, report = compile_model(model, model.relationships())
    owner = {
        r["dependent"]: q(r["sql_columns"][0][0])
        for r in report["relationships"]
        if r["principal"] == "Shop.Order"
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1), (2)')
        db.execute(
            f'INSERT INTO Line ("@set", Number, {owner["Shop.Line"]}) VALUES (?,1,1)',
            ("Orders(1)/Lines",),
        )
        insert = (
            f'INSERT INTO SpecialLine ("@set", Number, {owner["Shop.SpecialLine"]}) VALUES (?,1,2)'
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("Orders(1)/Lines",))
        db.execute('INSERT INTO Line ("@set", Number) VALUES (?,1)', ("Orders(2)/Specials",))
        db.execute(insert, ("Orders(2)/Specials",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_composite_owner_registration_is_atomic_when_a_multirow_insert_fails() -> None:
    xml = CATALOG.replace(
        '<PropertyRef Name="Id"/>', '<PropertyRef Name="Id"/><PropertyRef Name="Region"/>', 1
    )
    xml = xml.replace(
        '<NavigationProperty Name="Lines"',
        '<Property Name="Region" Type="Edm.String" Nullable="false"/><NavigationProperty Name="Lines"',
        1,
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    (rel,) = [r for r in report["relationships"] if r["principal"] == "Shop.Order"]
    owner = {p: q(c) for c, p in rel["sql_columns"]}
    registry = q(report["containment_targets"]["Shop.Order.Lines"]["scope_binding"]["table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO "Order" (Id, Region) VALUES (1,'east'),(1,'west')""")
        insert = f'INSERT INTO Line ("@set", Number, {owner["Id"]}, {owner["Region"]})'
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert + " VALUES ('scope-a',1,1,'east'),('scope-a',2,1,'west')")
        assert db.execute(f"SELECT count(*) FROM {registry}").fetchone() == (0,)
        db.execute(insert + " VALUES ('scope-a',1,1,'east'),('scope-b',1,1,'west')")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unbound_scope_can_be_completed_atomically_and_empty_unbound_scopes_are_removed() -> None:
    model = Model(CATALOG)
    sql, report = compile_model(model, model.relationships())
    rel = next(r for r in report["relationships"] if r["principal"] == "Shop.Order")
    owner = q(rel["sql_columns"][0][0])
    registry = q(report["containment_targets"]["Shop.Order.Lines"]["scope_binding"]["table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1)')
        db.execute(
            """INSERT INTO Line ("@set", Number) VALUES ('lines',1),('lines',2),('external',3)"""
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE Line SET {owner}=1 WHERE Number=1")
        db.execute(f"UPDATE Line SET {owner}=1 WHERE Number IN (1,2)")
        db.execute("DELETE FROM Line")
        assert db.execute(f'SELECT "@set", owner__Id FROM {registry}').fetchall() == [("lines", 1)]


@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
def test_owner_deletion_preserves_explicit_null_reset_semantics(action: str) -> None:
    model = Model(CATALOG.replace('Action="Cascade"', f'Action="{action}"'))
    sql, report = compile_model(model, model.relationships())
    rel = next(r for r in report["relationships"] if r["principal"] == "Shop.Order")
    owner = q(rel["sql_columns"][0][0])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1)')
        db.execute(
            f"""INSERT INTO Line ("@set", Number, {owner}) VALUES ('lines',1,1),('lines',2,1)"""
        )
        db.execute('DELETE FROM "Order"')
        assert db.execute(f"SELECT Number, {owner} FROM Line ORDER BY Number").fetchall() == [
            (1, None),
            (2, None),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def scalar_model(*, required: bool = False, keyless: bool = False) -> str:
    """Put the FK to a single contained target on the Order row."""
    declaration = 'Name="Detail" Type="S.Line" ContainsTarget="true"'
    if required:
        declaration += ' Nullable="false"'
    xml = CATALOG.replace(
        'Name="Lines" Type="Collection(S.Line)" ContainsTarget="true"', declaration
    )
    xml = xml.replace('<OnDelete Action="Cascade"/>', "")
    if keyless:
        xml = xml.replace('<Key><PropertyRef Name="Number"/></Key>', "")
        xml = xml.replace(
            'Name="Number" Type="Edm.Int32" Nullable="false"', 'Name="Number" Type="Edm.Int32"'
        )
    return xml


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("keyless", [False, True])
def test_scalar_scope_checks_existing_and_future_entities(required: bool, keyless: bool) -> None:
    model = Model(scalar_model(required=required, keyless=keyless))
    sql, report = compile_model(model, model.relationships())
    path = "Shop.Order.Detail"
    binding = report["containment_targets"][path]["scope_binding"]
    assert binding["owner_columns"] == {"owner__Id": "Id"}
    relation = next(rel for rel in report["relationships"] if rel["id"] == path)
    assert relation["dependent"] == "Shop.Order"
    columns = {target: q(source) for source, target in relation["sql_columns"]}
    key = "@id" if keyless else "Number"
    target_key = "one" if keyless else 1
    extra_key = "two" if keyless else 2
    insert_target = f'INSERT INTO Line ("@set", {q(key)}) VALUES (?, ?)'
    insert_owner = f'INSERT INTO "Order" (Id, {columns["@set"]}, {columns[key]}) VALUES (?, ?, ?)'
    scope = "Orders(1)/Detail"

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(insert_target, (scope, target_key))
        db.execute(insert_target, (scope, extra_key))
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute(insert_owner, (1, scope, target_key))
        assert db.execute(f'SELECT * FROM {q(binding["table"])}').fetchall() == []
        db.execute(f"DELETE FROM Line WHERE {q(key)}=?", (extra_key,))
        db.execute(insert_owner, (1, scope, target_key))
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute(insert_target, (scope, extra_key))
        db.execute(insert_target, ("Orders(2)/Detail", extra_key))
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute('UPDATE Line SET "@set"=? WHERE "@set"=?', (scope, "Orders(2)/Detail"))
        if required:
            with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
                db.execute('INSERT INTO "Order" (Id) VALUES (3)')
        else:
            db.execute('INSERT INTO "Order" (Id) VALUES (3)')
            db.execute(f'UPDATE "Order" SET {columns["@set"]}=NULL, {columns[key]}=NULL WHERE Id=1')
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute(insert_owner, (2, scope, target_key))
            rebind = f'UPDATE "Order" SET {columns["@set"]}=?, {columns[key]}=? WHERE Id=1'
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute(rebind, ("Orders(2)/Detail", extra_key))
            db.execute('DELETE FROM Line WHERE "@set"=?', (scope,))
            db.execute(insert_target, (scope, extra_key))
            db.execute(rebind, (scope, extra_key))
        db.execute('DELETE FROM "Order" WHERE Id=1')
        assert db.execute(f'SELECT * FROM {q(binding["table"])}').fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_scalar_containment_scopes_cover_subtypes_and_other_navigations() -> None:
    xml = (
        scalar_model()
        .replace('Name="Detail" Type="S.Line"', 'Name="Detail" Type="S.SpecialLine"')
        .replace(
            "</NavigationProperty>",
            '</NavigationProperty><NavigationProperty Name="Other" Type="S.Line" ContainsTarget="true"/>',
            1,
        )
        .replace(
            "</EntityContainer>", '<EntitySet Name="Lines" EntityType="S.Line"/></EntityContainer>'
        )
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        first = "Orders(1)/Detail"
        reserved = "Shop.Service/Lines"
        for scope in (first, reserved):
            db.execute('INSERT INTO Line ("@set", Number) VALUES (?,1)', (scope,))
            db.execute('INSERT INTO SpecialLine ("@set", Number) VALUES (?,1)', (scope,))
        for name, scope in (("Detail", first), ("Other", first), ("Other", reserved)):
            path = "Shop.Order." + name
            rel = next(r for r in report["relationships"] if r["id"] == path)
            fields = {target: q(source) for source, target in rel["sql_columns"]}
            insert = (
                f'INSERT INTO "Order" (Id, {fields["@set"]}, {fields["Number"]}) VALUES (?, ?, 1)'
            )
            if name == "Detail":
                db.execute(insert, (1, scope))
            else:
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute(insert, (2, scope))
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute('INSERT INTO Line ("@set", Number) VALUES (?,2)', (first,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_scalar_reference_preserves_explicit_fields_and_composite_owner_key() -> None:
    xml = (
        scalar_model()
        .replace(
            '<EntityType Name="Order"><Key><PropertyRef Name="Id"/></Key>',
            '<EntityType Name="Order"><Key><PropertyRef Name="Region"/><PropertyRef Name="Id"/></Key>'
            '<Property Name="Region" Type="Edm.String" Nullable="false"/>'
            '<Property Name="DetailNumber" Type="Edm.Int32"/>',
        )
        .replace(
            "</NavigationProperty>",
            '<ReferentialConstraint Property="DetailNumber" ReferencedProperty="Number"/></NavigationProperty>',
            1,
        )
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    path = "Shop.Order.Detail"
    binding = report["containment_targets"][path]["scope_binding"]
    assert binding["owner_columns"] == {"owner__Region": "Region", "owner__Id": "Id"}
    relation = next(r for r in report["relationships"] if r["id"] == path)
    fields = {target: q(source) for source, target in relation["sql_columns"]}
    assert fields["Number"] == q("DetailNumber")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        scope = "Orders(Region='West',Id=1)/Detail"
        db.execute('INSERT INTO Line ("@set", Number) VALUES (?, 1)', (scope,))
        insert = (
            f'INSERT INTO "Order" (Region, Id, {fields["@set"]}, DetailNumber) VALUES (?, 1, ?, 1)'
        )
        db.execute(insert, ("West", scope))
        db.execute(f'UPDATE "Order" SET {fields["@set"]}=NULL, DetailNumber=NULL')
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(insert.replace("INSERT INTO", "INSERT OR REPLACE INTO"), ("East", scope))
        assert db.execute(
            f'SELECT owner__Region, owner__Id FROM {q(binding["table"])}'
        ).fetchall() == [("West", 1)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_scalar_scope_counts_root_records_with_the_fk_on_the_subtype() -> None:
    xml = CATALOG.replace("Collection(S.Line)", "S.SpecialLine")
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    path = "Shop.Order.Lines"
    rel = next(r for r in report["relationships"] if r["id"] == path)
    assert rel["dependent"] == "Shop.SpecialLine"
    ((owner_column, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order" (Id) VALUES (1)')
        scope = "Orders(1)/Lines"
        db.execute('INSERT INTO Line ("@set", Number) VALUES (?,1), (?,2)', (scope, scope))
        subtype = f'INSERT INTO SpecialLine ("@set", Number, {q(owner_column)}) VALUES (?,1,1)'
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute(subtype, (scope,))
        db.execute("DELETE FROM Line WHERE Number=2")
        db.execute(subtype, (scope,))
        with pytest.raises(sqlite3.IntegrityError, match="single-valued containment"):
            db.execute('INSERT INTO Line ("@set", Number) VALUES (?,2)', (scope,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
