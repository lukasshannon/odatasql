"""Exercise recursive containment using physical SQLite rows and generated FK columns."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def recipe(navigations: str, extra_types: str = "") -> tuple[str, dict]:
    model = Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Node"><Key><PropertyRef Name="Region"/><PropertyRef Name="Id"/></Key>
        <Property Name="Region" Type="Edm.String" Nullable="false"/>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{navigations}</EntityType>
        {extra_types}</Schema></edmx:DataServices></edmx:Edmx>"""
    )
    return compile_model(model, model.relationships())


def child_navigation(collection: bool) -> str:
    target = "Collection(Catalog.Node)" if collection else "Catalog.Node"
    return f'<NavigationProperty Name="Child" Type="{target}" ContainsTarget="true"/>'


def set_reference(report: dict, path: str) -> str:
    """Assign an FK between test nodes with equal local keys and different scopes."""
    relation = next(r for r in report["relationships"] if path in r["navigation_sources"])
    dependent = report["entities"][relation["dependent"]]["table"]
    fields = {target: q(source) for source, target in relation["sql_columns"]}
    return f"""UPDATE {q(dependent)}
        SET {fields["@set"]}=?, {fields["Region"]}='west', {fields["Id"]}=1
        WHERE "@set"=? AND Region='west' AND Id=1"""


def insert_node(db: sqlite3.Connection, scope: str, table: str = "Node") -> None:
    db.execute(f'INSERT INTO {q(table)} ("@set", Region, Id) VALUES (?, ?, 1)', (scope, "west"))


@pytest.mark.parametrize("collection", [True, False], ids=["fk-on-child", "fk-on-owner"])
@pytest.mark.parametrize("length", [1, 3], ids=["self-parent", "three-nodes"])
def test_owned_scope_cannot_become_its_own_ancestor(collection: bool, length: int) -> None:
    sql, report = recipe(child_navigation(collection))
    update = set_reference(report, "Catalog.Node.Child")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        scopes = [f"scope-{i}" for i in range(length)]
        for scope in scopes:
            insert_node(db, scope)
        for owner, child in zip(scopes, scopes[1:]):
            db.execute(update, (owner, child) if collection else (child, owner))
        parent, child = scopes[-1], scopes[0]
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(update, (parent, child) if collection else (child, parent))
        insert_node(db, "external-root")
        db.execute(update, ("external-root", child) if collection else (child, "external-root"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cycle_across_different_navigations_and_a_joined_subtype() -> None:
    detail = '<NavigationProperty Name="Detail" Type="Catalog.Special" ContainsTarget="true"/>'
    sql, report = recipe(
        child_navigation(True) + detail, '<EntityType Name="Special" BaseType="Catalog.Node"/>'
    )
    children = set_reference(report, "Catalog.Node.Child")
    scalar = set_reference(report, "Catalog.Node.Detail")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for scope in ("first", "second", "third"):
            insert_node(db, scope)
        insert_node(db, "first", table="Special")
        db.execute(children, ("first", "second"))
        db.execute(children, ("second", "third"))
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(scalar, ("first", "third"))
        insert_node(db, "fourth")
        insert_node(db, "fourth", table="Special")
        db.execute(scalar, ("fourth", "third"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_multirow_statement_rolls_back_every_edge_when_it_closes_a_cycle() -> None:
    sql, report = recipe(child_navigation(True))
    (rel,) = report["relationships"]
    columns = {target: q(source) for source, target in rel["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for scope in ("a", "b", "c"):
            insert_node(db, scope)
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(f"""UPDATE OR IGNORE Node SET {columns["@set"]}=CASE "@set"
                WHEN 'a' THEN 'c' WHEN 'b' THEN 'a' ELSE 'b' END,
                {columns["Region"]}=Region, {columns["Id"]}=Id""")
        assert db.execute(
            f'SELECT count(*) FROM Node WHERE {columns["@set"]} IS NOT NULL'
        ).fetchone() == (0,)
        update = set_reference(report, "Catalog.Node.Child")
        db.execute(update, ("a", "b"))
        db.execute(update, ("b", "c"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_insert_cannot_introduce_a_self_edge_even_with_deferred_foreign_keys() -> None:
    sql, report = recipe(child_navigation(False))
    (rel,) = report["relationships"]
    columns = {target: q(source) for source, target in rel["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(f"""INSERT OR REPLACE INTO Node (
                "@set", Region, Id, {columns["@set"]}, {columns["Region"]}, {columns["Id"]}
            ) VALUES ('loop','west',1,'loop','west',1)""")
        assert db.execute("SELECT count(*) FROM Node").fetchone() == (0,)
        insert_node(db, "root")
        db.commit()


def test_deep_scope_chain_accepts_a_root_and_rejects_a_back_edge() -> None:
    sql, report = recipe(child_navigation(False))
    update = set_reference(report, "Catalog.Node.Child")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for index in range(1101):
            insert_node(db, str(index))
        # Build from the leaf upwards so most individual checks are short.
        db.executemany(update, ((str(index), str(index - 1)) for index in range(1100, 0, -1)))
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(update, ("0", "1100"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unscoped_owner_remains_a_valid_root_for_recursive_descendants() -> None:
    folder = """<EntityType Name="Shelf"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Roots" Type="Collection(Catalog.Node)" ContainsTarget="true"/>
        </EntityType>"""
    sql, report = recipe(child_navigation(True), folder)
    root_relationship = next(r for r in report["relationships"] if r["id"] == "Catalog.Shelf.Roots")
    ((shelf_column, _),) = root_relationship["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shelf (Id) VALUES (1)")
        root_insert = f'INSERT INTO Node ("@set", Region, Id, {q(shelf_column)}) VALUES (?,?,?,1)'
        for member in (1, 2):
            db.execute(root_insert, ("shelf-roots", "west", member))
        insert_node(db, "child")
        update = set_reference(report, "Catalog.Node.Child")
        db.execute(update, ("shelf-roots", "child"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_deleting_an_owner_releases_its_ancestry_across_navigations() -> None:
    first = child_navigation(False)
    sql, report = recipe(first + first.replace('Name="Child"', 'Name="Other"'))
    child = set_reference(report, "Catalog.Node.Child")
    other = set_reference(report, "Catalog.Node.Other")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert_node(db, "a")
        insert_node(db, "b")
        db.execute(child, ("b", "a"))
        with pytest.raises(sqlite3.IntegrityError, match="containment cycle"):
            db.execute(other, ("a", "b"))
        db.execute('DELETE FROM Node WHERE "@set"=?', ("a",))
        insert_node(db, "a")
        db.execute(other, ("a", "b"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
