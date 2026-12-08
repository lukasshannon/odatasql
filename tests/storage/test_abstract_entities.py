"""Enforce concrete runtime types at SQLite transaction boundaries."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(types: str, version: str = "4.01") -> tuple[str, MappingReport]:
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">
        <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
        {types}</Schema></DataServices></Edmx>""")
    return compile_model(model, model.relationships())


ROOT = """<EntityType Name="Asset" Abstract="true"><Key><PropertyRef Name="Id"/><PropertyRef Name="Zone"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Zone" Type="Edm.String" Nullable="false"/>
        </EntityType>"""
BOOK = '<EntityType Name="Book" BaseType="D.Asset"/>'
MAP = '<EntityType Name="Map" BaseType="D.Asset"/>'
SETS = """<EntityContainer Name="Catalog"><EntitySet Name="Live" EntityType="D.Asset"/>
          <EntitySet Name="Archive" EntityType="D.Asset"/></EntityContainer>"""


@pytest.mark.parametrize("other", ["", MAP])
def test_commit_requires_complete_scoped_key_and_can_be_repaired(other: str) -> None:
    sql, report = recipe(ROOT + BOOK + other + SETS)
    assert report["entities"]["Demo.Asset"]["abstract"] is True
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for scope in ("Demo.Catalog/Live", "Demo.Catalog/Archive"):
            db.execute('INSERT INTO Asset(Id,Zone,"@set") VALUES (1,?,?)', ("west", scope))
        db.execute("""INSERT INTO Book(Id,Zone,"@set") VALUES (1,'west','Demo.Catalog/Live')""")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        subtype = "Map" if other else "Book"
        db.execute(
            f"""INSERT INTO "{subtype}"(Id,Zone,"@set") VALUES (1,'west','Demo.Catalog/Archive')"""
        )
        db.commit()
        db.execute("DELETE FROM Book WHERE \"@set\"='Demo.Catalog/Live'")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.rollback()
        db.execute("DELETE FROM Asset WHERE \"@set\"='Demo.Catalog/Live'")
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_required_subtype_at_every_abstract_level_and_reclassification() -> None:
    branch = '<EntityType Name="Media" Abstract="true" BaseType="D.Asset"/>'
    sql, _ = recipe(ROOT + branch + BOOK + '<EntityType Name="Film" BaseType="D.Media"/>')
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Asset VALUES (1,'north')")
        db.execute("INSERT INTO Media VALUES (1,'north')")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute("INSERT INTO Film VALUES (1,'north')")
        db.commit()
        db.execute("DELETE FROM Media")
        db.execute("INSERT INTO Book VALUES (1,'north')")
        db.commit()
        assert db.execute("SELECT * FROM Film").fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_key_introduced_on_subtype_tracks_local_parent_on_replacement_and_update() -> None:
    sql, _ = recipe("""<EntityType Name="Asset" Abstract="true"/>
        <EntityType Name="Book" BaseType="D.Asset"><Key><PropertyRef Name="Code"/></Key>
        <Property Name="Code" Type="Edm.String" Nullable="false"/></EntityType>
        <EntityType Name="Map" BaseType="D.Asset"/>""")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("PRAGMA recursive_triggers=OFF")
        db.execute("INSERT INTO Asset VALUES ('a'),('b')")
        db.execute("""INSERT INTO Book(Code,"@id") VALUES ('one','a'),('two','b')""")
        db.commit()
        db.execute("""INSERT OR REPLACE INTO Book(Code,"@id") VALUES ('one','b')""")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute("INSERT INTO Map VALUES ('a')")
        db.commit()
        db.execute("INSERT INTO Asset VALUES ('c')")
        db.execute("""UPDATE Book SET "@id"='c' WHERE Code='one'""")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute("DELETE FROM Asset WHERE \"@id\"='b'")
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_internal_membership_cannot_forge_an_instance_or_bypass_commit_check() -> None:
    sql, _ = recipe(ROOT + BOOK + MAP)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Asset VALUES (1,'north')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO "@concrete/Asset"(Id,Zone,"@type") VALUES (1,'north','Book')"""
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO "@concrete/Asset"(Id,Zone,"@type") VALUES (1,'north','Other')"""
            )
        db.execute("INSERT INTO Map VALUES (1,'north')")
        db.commit()
        db.execute("""DELETE FROM "@concrete/Asset" """)
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.rollback()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_child_first_deferred_import_and_savepoint_rollback() -> None:
    sql, _ = recipe(ROOT + BOOK + MAP)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute("INSERT INTO Book VALUES (1,'w')")
        db.execute("INSERT INTO Asset VALUES (1,'w')")
        db.commit()
        db.execute("BEGIN")
        db.execute("SAVEPOINT change_type")
        db.execute("DELETE FROM Book")
        db.execute("INSERT INTO Map VALUES (1,'w')")
        db.execute("ROLLBACK TO change_type")
        db.commit()
        assert db.execute("SELECT * FROM Book").fetchall() == [(1, "w")]
        assert db.execute("SELECT * FROM Map").fetchall() == []


def test_abstract_leaf_has_no_storable_instances() -> None:
    sql, _ = recipe(ROOT)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Asset VALUES (1,'north')")


def test_wide_family_preserves_membership_when_changing_branches() -> None:
    types = "".join(f'<EntityType Name="T{i}" BaseType="D.Asset"/>' for i in range(260))
    sql, _ = recipe(ROOT + types)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("PRAGMA recursive_triggers=OFF")
        db.execute("INSERT INTO Asset VALUES (1,'w')")
        db.execute("INSERT INTO T259 VALUES (1,'w')")
        db.commit()
        db.execute("DELETE FROM T259")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute("INSERT INTO T0 VALUES (1,'w')")
        db.commit()
        db.execute("DELETE FROM Asset")
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_spurious_abstract_flag_cannot_silently_create_a_concrete_table() -> None:
    with pytest.raises(ValueError, match="Demo.Asset: invalid Abstract"):
        recipe(ROOT.replace('Abstract="true"', 'Abstract="yes"'))


@pytest.mark.parametrize("version", ["4.0", "4.01"])
def test_abstract_entity_cannot_derive_from_concrete_entity(version: str) -> None:
    with pytest.raises(ValueError, match="Demo.Book.*abstract.*Demo.Asset"):
        recipe(
            ROOT.replace(' Abstract="true"', "")
            + BOOK.replace("BaseType=", 'Abstract="true" BaseType='),
            version,
        )
