"""Run directional OData many-to-many delete rules through generated SQLite DDL."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def navigation(name: str, target: str, partner: str, action: str | None) -> str:
    rule = f'<OnDelete Action="{action}"/>' if action else ""
    return f"""<NavigationProperty Name="{name}" Type="Collection(C.{target})" Partner="{partner}">
        {rule}<Annotation Term="Semantics.RelationshipId" String="Stock"/></NavigationProperty>"""


def compile_catalog(declarations: str, index: dict | None = None) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog" Alias="C">
        {declarations}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships(index))


def entity(name: str, members: str) -> str:
    return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>"""


def recipe(
    forward: str | None, reverse: str | None, indexed: bool = False
) -> tuple[str, MappingReport]:
    shelf = entity("Shelf", navigation("Books", "Book", "Shelves", forward))
    book = entity("Book", navigation("Shelves", "Shelf", "Books", reverse))
    # Reverse the companion ends relative to the order of the CSDL declarations.
    index = {
        "relationships": [
            {
                "id": "Stock",
                "constraints": [],
                "ends": [
                    {"role": "shelf", "type": "C.Shelf", "multiplicity": "*"},
                    {"role": "book", "type": "C.Book", "multiplicity": "*"},
                ],
            }
        ]
    }
    return compile_catalog(shelf + book, index if indexed else None)


def stock(db: sqlite3.Connection, sql: str, report: MappingReport) -> tuple[str, str, str]:
    db.executescript(sql)
    db.execute("INSERT INTO Shelf VALUES (1),(2),(3)")
    db.execute("INSERT INTO Book VALUES (11),(12),(13)")
    (rel,) = report["relationships"]
    link = q(rel["link_table"])
    cols = {role: q(pairs[0][0]) for role, pairs in rel["link_columns"].items()}
    shelf, book = (
        cols[rel["navigation_sources"][path]]
        for path in ("Catalog.Shelf.Books", "Catalog.Book.Shelves")
    )
    db.execute(f"INSERT INTO {link}({shelf},{book}) VALUES (1,11),(1,12),(2,12),(3,13)")
    return link, shelf, book


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
def test_reset_removes_only_incident_links_and_none_protects_the_inverse(
    action: str, indexed: bool
) -> None:
    sql, report = recipe(action, "None", indexed)
    (rel,) = report["relationships"]
    role = rel["navigation_sources"]["Catalog.Shelf.Books"]
    assert rel["link_delete_actions"][role] == action
    with closing(sqlite3.connect(":memory:")) as db:
        link, shelf, book = stock(db, sql, report)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Book WHERE Id=12")
        db.execute("DELETE FROM Shelf WHERE Id=1")
        assert db.execute(f"SELECT {shelf},{book} FROM {link} ORDER BY 1").fetchall() == [
            (2, 12),
            (3, 13),
        ]
        assert db.execute("SELECT Id FROM Book ORDER BY Id").fetchall() == [(11,), (12,), (13,)]
        db.execute("DELETE FROM Book WHERE Id=11")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("inverse", "remaining_shelves"), [(None, [2, 3]), ("SetNull", [2, 3]), ("Cascade", [3])]
)
def test_cascade_deletes_linked_entities_and_follows_only_declared_directions(
    inverse: str | None, remaining_shelves: list[int]
) -> None:
    sql, report = recipe("Cascade", inverse)
    with closing(sqlite3.connect(":memory:")) as db:
        link, shelf, book = stock(db, sql, report)
        assert db.execute("PRAGMA recursive_triggers").fetchone() == (1,)
        db.execute(f"DELETE FROM {link} WHERE {shelf}=3")
        assert db.execute("SELECT Id FROM Book WHERE Id=13").fetchone() == (13,)
        db.execute(f"INSERT INTO {link}({shelf},{book}) VALUES (3,13)")
        db.execute("DELETE FROM Shelf WHERE Id=1")
        assert db.execute("SELECT Id FROM Shelf ORDER BY Id").fetchall() == [
            (i,) for i in remaining_shelves
        ]
        assert db.execute("SELECT Id FROM Book").fetchall() == [(13,)]
        assert db.execute(f"SELECT {shelf},{book} FROM {link}").fetchall() == [(3, 13)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_blocked_shared_target_rolls_back_all_deletes() -> None:
    sql, report = recipe("Cascade", "None")
    with closing(sqlite3.connect(":memory:")) as db:
        link, shelf, book = stock(db, sql, report)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Shelf WHERE Id=1")
        assert db.execute("SELECT count(*) FROM Shelf").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM Book").fetchone() == (3,)
        assert db.execute(f"SELECT count(*) FROM {link}").fetchone() == (4,)
        db.execute(f"DELETE FROM {link} WHERE {shelf}=2 AND {book}=12")
        db.execute("DELETE FROM Shelf WHERE Id=1")
        assert db.execute("SELECT Id FROM Book").fetchall() == [(13,)]


@pytest.mark.parametrize("indexed", [True, False])
def test_directed_self_cascade_handles_cycles_and_leaves_an_unrelated_branch(indexed: bool) -> None:
    navs = navigation("Next", "Old", "Previous", "Cascade") + navigation(
        "Previous", "Old", "Next", None
    )
    index = {
        "relationships": [
            {
                "id": "Stock",
                "constraints": [],
                "ends": [
                    {"role": role, "type": "C.Old", "multiplicity": "*"}
                    for role in ("first", "second")
                ],
            }
        ]
    }
    sql, report = compile_catalog(entity("Old", navs), index if indexed else None)
    (rel,) = report["relationships"]
    source = rel["navigation_sources"]["Catalog.Old.Next"]
    target = rel["navigation_sources"]["Catalog.Old.Previous"]
    link = q(rel["link_table"])
    a, b = (q(rel["link_columns"][role][0][0]) for role in (source, target))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Old VALUES (1),(2),(3),(4),(5)")
        db.execute(f"INSERT INTO {link}({a},{b}) VALUES (1,1),(1,2),(2,3),(3,1),(4,2),(4,5)")
        db.execute("DELETE FROM Old WHERE Id=1")
        assert db.execute("SELECT Id FROM Old ORDER BY Id").fetchall() == [(4,), (5,)]
        assert db.execute(f"SELECT {a},{b} FROM {link}").fetchall() == [(4, 5)]


def test_explicit_none_blocks_a_self_link_even_with_inverse_reset_and_deferred_checks() -> None:
    navs = navigation("Next", "Node", "Previous", "None") + navigation(
        "Previous", "Node", "Next", "SetNull"
    )
    sql, report = compile_catalog(entity("Node", navs))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Node VALUES (1)")
        db.execute(f'INSERT INTO {q(report["relationships"][0]["link_table"])} VALUES (1,1)')
        db.execute("PRAGMA defer_foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError, match="cannot delete with related"):
            db.execute("DELETE FROM Node")
        assert db.execute("SELECT Id FROM Node").fetchall() == [(1,)]


@pytest.mark.parametrize("indexed", [True, False])
def test_symmetric_self_partner_removes_links_at_either_end(indexed: bool) -> None:
    nav = navigation("Peers", "Node", "Peers", "SetDefault")
    index = {
        "relationships": [
            {
                "id": "Stock",
                "constraints": [],
                "ends": [
                    {"role": role, "type": "C.Node", "multiplicity": "*"} for role in ("a", "b")
                ],
            }
        ]
    }
    sql, report = compile_catalog(entity("Node", nav), index if indexed else None)
    (rel,) = report["relationships"]
    assert rel["link_delete_actions"] == {"principal": "SetDefault", "dependent": "SetDefault"}
    link = q(rel["link_table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Node VALUES (1),(2),(3)")
        db.execute(f"INSERT INTO {link} VALUES (1,2),(2,3),(1,3)")
        db.execute("DELETE FROM Node WHERE Id=2")
        assert db.execute(f"SELECT * FROM {link}").fetchall() == [(1, 3)]
        assert db.execute("SELECT Id FROM Node ORDER BY Id").fetchall() == [(1,), (3,)]


def test_legacy_association_cascades_from_the_declared_role() -> None:
    def legacy_nav(name: str, source: str, target: str) -> str:
        return f'<NavigationProperty Name="{name}" Relationship="C.Stock" FromRole="{source}" ToRole="{target}"/>'

    declarations = entity("Book", legacy_nav("Shelves", "B", "S")) + entity(
        "Shelf", legacy_nav("Books", "S", "B")
    )
    model = Model(f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
        <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Catalog" Alias="C">
        {declarations}<Association Name="Stock"><End Role="B" Type="C.Book" Multiplicity="*"/>
        <End Role="S" Type="C.Shelf" Multiplicity="*"><OnDelete Action="Cascade"/></End></Association>
        </Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        stock(db, sql, report)
        db.execute("DELETE FROM Shelf WHERE Id=1")
        assert db.execute("SELECT Id FROM Book").fetchall() == [(13,)]
        assert db.execute("SELECT Id FROM Shelf ORDER BY Id").fetchall() == [(2,), (3,)]


def test_cascade_uses_full_scoped_identity_and_removes_the_joined_entity_root() -> None:
    declarations = (
        entity("Shelf", navigation("Books", "Edition", "Shelves", "Cascade"))
        + """
        <EntityType Name="Record" Abstract="true"><Property Name="Label" Type="Edm.String"/></EntityType>
        <EntityType Name="Book" BaseType="C.Record"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Edition" BaseType="C.Book">"""
        + navigation("Shelves", "Shelf", "Books", None)
        + """
        </EntityType><EntityContainer Name="Service">
          <EntitySet Name="Current" EntityType="C.Edition"/><EntitySet Name="Archive" EntityType="C.Edition"/>
        </EntityContainer>"""
    )
    sql, report = compile_catalog(declarations)
    (rel,) = report["relationships"]
    ends = {
        path: {parent: q(child) for child, parent in rel["link_columns"][role]}
        for path, role in rel["navigation_sources"].items()
    }
    source, target = ends["Catalog.Shelf.Books"], ends["Catalog.Edition.Shelves"]
    link = q(rel["link_table"])
    current, archive = "Catalog.Service/Current", "Catalog.Service/Archive"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shelf VALUES (1),(2)")
        for shelf, scope in ((1, current), (2, archive)):
            db.execute("""INSERT INTO Record("@set","@id") VALUES (?,'row')""", (scope,))
            db.execute("""INSERT INTO Book("@set","@id",Id) VALUES (?,'row',5)""", (scope,))
            db.execute('INSERT INTO Edition("@set",Id) VALUES (?,5)', (scope,))
            db.execute(
                f'INSERT INTO {link}({source["Id"]},{target["@set"]},{target["Id"]}) VALUES (?,?,5)',
                (shelf, scope),
            )
        db.execute("DELETE FROM Shelf WHERE Id=1")
        for table in ("Record", "Book", "Edition"):
            assert db.execute(f'SELECT "@set" FROM {table}').fetchall() == [(archive,)]
        assert db.execute(f'SELECT {source["Id"]},{target["@set"]} FROM {link}').fetchall() == [
            (2, archive)
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
