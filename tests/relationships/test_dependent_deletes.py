"""Exercise OData delete actions declared on the row that holds a scalar FK."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html
from odatasql.sqlite.storage.columns import q


def recipe(declarations: str) -> tuple[str, dict]:
    model = Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" Alias="C" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        {declarations}</Schema></edmx:DataServices></edmx:Edmx>"""
    )
    return compile_model(model, model.relationships())


def entity(name: str, fields: str = "", *, base: str | None = None) -> str:
    if base:
        return f'<EntityType Name="{name}" BaseType="C.{base}">{fields}</EntityType>'
    return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{fields}</EntityType>"""


def nav(name: str, target: str, action: str, constraints: str = "") -> str:
    return f'<NavigationProperty Name="{name}" Type="C.{target}"><OnDelete Action="{action}"/>{constraints}</NavigationProperty>'


def test_recursive_cascade_uses_old_keys_and_terminates_on_cycles(tmp_path: Path) -> None:
    sql, report = recipe(entity("Node", nav("Next", "Node", "Cascade")))
    (rel,) = report["relationships"]
    assert rel["on_dependent_delete"] == "Cascade"
    assert "on_delete" not in rel
    assert report["required_pragmas"]["recursive_triggers"] == 1
    ((fk, _),) = rel["sql_columns"]
    database = tmp_path / "nodes.sqlite"
    with closing(sqlite3.connect(database)) as creation:
        creation.row_factory = sqlite3.Row
        creation.executescript(sql)
        html = schema_html(creation, None, report)
    settings = "PRAGMA foreign_keys = 1;\nPRAGMA recursive_triggers = 1;"
    assert f"<code>{settings}</code>" in html
    with closing(sqlite3.connect(database)) as db:
        db.executescript(settings)
        db.execute("INSERT INTO Node (Id) VALUES (1),(2),(3),(4)")
        db.executemany(f"UPDATE Node SET {q(fk)}=? WHERE Id=?", [(2, 1), (3, 2), (1, 3)])
        db.execute("DELETE FROM Node WHERE Id=1")
        assert db.execute("SELECT Id FROM Node").fetchall() == [(4,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cascade_from_required_complex_target_translates_keyless_base_identity() -> None:
    fields = (
        '<ComplexType Name="Info">'
        + nav("Picked", "Leaf", "Cascade").replace(
            'Type="C.Leaf"', 'Type="C.Leaf" Nullable="false"'
        )
        + "</ComplexType>"
    )
    sql, report = recipe(
        fields
        + '<EntityType Name="Root"/>'
        + entity("Kind").replace('Name="Kind">', 'Name="Kind" BaseType="C.Root">')
        + entity("Leaf", base="Kind")
        + entity("Holder", '<Property Name="Info" Type="C.Info"/>')
    )
    (loc,) = report["complex_navigations"]["Catalog.Info.Picked"]["locations"]
    assert loc["on_delete"] == "Cascade"
    ((fk, _),) = loc["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Root ("@id") VALUES ('one'),('two')""")
        db.execute("""INSERT INTO Kind (Id,"@id") VALUES (1,'one'),(2,'two')""")
        db.execute("INSERT INTO Leaf (Id) VALUES (1),(2)")
        db.execute(f"INSERT INTO Holder (Id, Info__present, {q(fk)}) VALUES (1,1,2),(2,0,NULL)")
        db.execute("DELETE FROM Holder")
        assert db.execute('SELECT "@id" FROM Root').fetchall() == [("one",)]
        assert db.execute("SELECT Id FROM Leaf").fetchall() == [(1,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("action,expected", [("SetNull", None), ("SetDefault", "ready")])
def test_reverse_reset_preserves_shared_fields_and_inferred_keys(
    action: str, expected: str | None
) -> None:
    props = '<Property Name="Shared" Type="Edm.String"/><Property Name="State" Type="Edm.String" DefaultValue="ready"/>'
    shared = '<ReferentialConstraint Property="Shared" ReferencedProperty="Shared"/>'
    state = '<ReferentialConstraint Property="State" ReferencedProperty="State"/>'
    source = entity("Source", props + nav("Active", "Old", action, shared + state))
    other = entity("Observer", props + nav("Tracked", "Old", "None", shared))
    sql, report = recipe(source + other + entity("Old", props))
    rel = next(r for r in report["relationships"] if r["id"] == "Catalog.Source.Active")
    assert rel["shared_principal_properties"] == ["Shared"]
    ((fk, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Old VALUES (1,'x','used'),(2,'x','also used')")
        db.execute(f"INSERT INTO Source (Id,Shared,State,{q(fk)}) VALUES (17,'x','used',1)")
        db.execute("DELETE FROM Source")
        assert db.execute("SELECT Id,Shared,State FROM Old ORDER BY Id").fetchall() == [
            (1, "x", expected),
            (2, "x", "also used"),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reverse_restrict_protects_live_targets_on_delete_and_replace() -> None:
    sql, report = recipe(entity("Source", nav("Target", "Target", "None")) + entity("Target"))
    (rel,) = report["relationships"]
    ((fk, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Target VALUES (1)")
        db.execute(f"INSERT INTO Source (Id,{q(fk)}) VALUES (1,1),(2,NULL)")
        with pytest.raises(sqlite3.IntegrityError, match="prevents deletion"):
            db.execute("DELETE FROM Source")
        with pytest.raises(sqlite3.IntegrityError, match="prevents deletion"):
            db.execute("INSERT OR REPLACE INTO Source (Id) VALUES (1)")
        db.execute("DELETE FROM Source WHERE Id=2")
        db.execute(f"UPDATE Source SET {q(fk)}=NULL")
        db.execute("DELETE FROM Source")
        assert db.execute("SELECT Id FROM Target").fetchall() == [(1,)]


def test_set_default_cannot_transfer_subtype_to_a_different_base_entity() -> None:
    reused_key = '<ReferentialConstraint Property="TargetId" ReferencedProperty="Id"/>'
    root = entity("Base").replace('Nullable="false"', 'Nullable="false" DefaultValue="2"')
    source = entity(
        "Ref",
        '<Property Name="TargetId" Type="Edm.Int32"/>'
        + nav("Chosen", "Child", "SetDefault", reused_key),
    )
    sql, _ = recipe(root + entity("Child", base="Base") + source)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Base (Id) VALUES (1),(2)")
        db.execute("INSERT INTO Child (Id) VALUES (1)")
        db.execute("INSERT INTO Ref (Id,TargetId) VALUES (9,1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Ref")
        assert db.execute("SELECT Id FROM Child").fetchall() == [(1,)]
        assert db.execute("SELECT TargetId FROM Ref").fetchall() == [(1,)]


@pytest.mark.parametrize("source_first", [False, True])
def test_both_navigation_ends_can_declare_distinct_actions(source_first: bool) -> None:
    parent = entity(
        "Box",
        '<NavigationProperty Name="Parts" Type="Collection(C.Part)" Partner="Owner"><OnDelete Action="Cascade"/></NavigationProperty>',
    )
    child = entity(
        "Part",
        '<Property Name="OwnerId" Type="Edm.Int32"/>'
        '<NavigationProperty Name="Owner" Type="C.Box" Partner="Parts">'
        '<ReferentialConstraint Property="OwnerId" ReferencedProperty="Id"/>'
        '<OnDelete Action="None"/></NavigationProperty>',
    )
    sql, report = recipe(child + parent if source_first else parent + child)
    (relation,) = report["relationships"]
    assert (relation["on_delete"], relation["on_dependent_delete"]) == ("Cascade", "None")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Box VALUES (1)")
        db.execute("INSERT INTO Part VALUES (2,1)")
        with pytest.raises(sqlite3.IntegrityError, match="prevents deletion"):
            db.execute("DELETE FROM Part WHERE Id=2")
        db.execute("DELETE FROM Box")
        assert db.execute("SELECT Id FROM Part").fetchall() == []


def test_deep_subtype_cascade_can_reach_the_root_beyond_sqlites_join_limit() -> None:
    levels = 70
    derived = "".join(entity(f"Level{i}", base=f"Level{i-1}") for i in range(1, levels))
    sql, report = recipe(
        entity("Level0") + derived + entity("Ref", nav("Chosen", f"Level{levels-1}", "Cascade"))
    )
    (relation,) = report["relationships"]
    ((fk, _),) = relation["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for i in range(levels):
            db.execute(f"INSERT INTO Level{i} (Id) VALUES (1)")
        db.execute(f"INSERT INTO Ref (Id,{q(fk)}) VALUES (9,1)")
        db.execute("DELETE FROM Ref")
        assert db.execute("SELECT Id FROM Level0").fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reset_recognizes_key_usage_through_another_subtype() -> None:
    constraint = '<ReferentialConstraint Property="TargetId" ReferencedProperty="Id"/>'
    fields = '<Property Name="TargetId" Type="Edm.Int32"/>'
    first = entity("First", fields + nav("A", "Base", "SetNull", constraint))
    second = entity("Second", fields + nav("B", "Child", "None", constraint))
    sql, report = recipe(entity("Base") + entity("Child", base="Base") + first + second)
    relation = next(r for r in report["relationships"] if r["id"] == "Catalog.First.A")
    assert relation["shared_principal_properties"] == ["Id"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Base VALUES (8)")
        db.execute("INSERT INTO Child VALUES (8)")
        db.execute("INSERT INTO First VALUES (1,8)")
        db.execute("INSERT INTO Second VALUES (2,8)")
        db.execute("DELETE FROM First")
        assert db.execute("SELECT Id FROM Base").fetchall() == [(8,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("abstract_base", [False, True])
@pytest.mark.parametrize("declared", [False, True])
def test_parent_cascade_deletes_the_entire_joined_target(
    abstract_base: bool, declared: bool
) -> None:
    team = entity(
        "Team",
        '<NavigationProperty Name="Tasks" Type="Collection(C.Task)" Partner="Team"><OnDelete Action="Cascade"/></NavigationProperty>',
    )
    root = '<EntityType Name="Record"' + (' Abstract="true"' if abstract_base else "") + "/>"
    item = entity("Item").replace('Name="Item">', 'Name="Item" BaseType="C.Record">')
    fields = (
        '<Property Name="TeamId" Type="Edm.Int32"/><NavigationProperty Name="Team" Type="C.Team">'
    )
    if declared:
        fields += '<ReferentialConstraint Property="TeamId" ReferencedProperty="Id"/>'
    schema = (
        team
        + root
        + item
        + entity("Task", fields + "</NavigationProperty>", base="Item")
        + entity("Memo", base="Item")
    )
    sql, report = recipe(schema)
    (relation,) = report["relationships"]
    assert relation["cascade_root_table"] == "Record"
    ((fk, _),) = relation["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Team(Id) VALUES (1),(2)")
        db.executemany('INSERT INTO Record("@id") VALUES (?)', [("r1",), ("r2",), ("memo",)])
        db.executemany(
            'INSERT INTO Item(Id,"@id") VALUES (?,?)', [(11, "r1"), (22, "r2"), (33, "memo")]
        )
        db.executemany(f"INSERT INTO Task(Id,{q(fk)}) VALUES (?,?)", [(11, 1), (22, 2)])
        db.execute("INSERT INTO Memo(Id) VALUES (33)")
        db.commit()
        db.execute("DELETE FROM Team WHERE Id=1")
        db.commit()
        assert db.execute('SELECT "@id" FROM Record ORDER BY 1').fetchall() == [("memo",), ("r2",)]
        assert db.execute("SELECT Id FROM Item ORDER BY Id").fetchall() == [(22,), (33,)]
        assert db.execute("SELECT Id FROM Task").fetchall() == [(22,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
