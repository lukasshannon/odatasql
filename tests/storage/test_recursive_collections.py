"""Exercise typed recursive collection storage through the public compiler and stock SQLite."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(
    root: str = "Collection(F.Node)", nullable: str = "false", choices_nullable: str = "true"
) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Forest" Alias="F">
        <ComplexType Name="Node"><Property Name="Label" Type="Edm.String" MaxLength="8" Nullable="false"/>
          <Property Name="Children" Type="Collection(F.Node)" Nullable="false"/>
          <Property Name="Choices" Type="Collection(Forest.Node)" Nullable="{choices_nullable}"/>
          <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/></ComplexType>
        <EntityType Name="Tree"><Key><PropertyRef Name="Id"/><PropertyRef Name="Zone"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Zone" Type="Edm.String" Nullable="false"/>
          <Property Name="Root" Type="{root}" Nullable="{nullable}"/></EntityType>
      </Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())


def test_branches_round_trip_and_enforce_scoped_parentage() -> None:
    sql, report = recipe()
    nodes, tags = report["collections"]
    assert nodes["owner_columns"] == ["owner__Id", "owner__Zone"]
    assert nodes["recursion"]["members"] == {
        "Children": {"nullable_items": False},
        "Choices": {"nullable_items": True},
    }
    assert tags["owner_columns"] == ["owner__owner__Id", "owner__owner__Zone", "owner__@node"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Tree VALUES (1,'west'),(1,'east')")
        put = """INSERT INTO Tree__Root(owner__Id,owner__Zone,"@node","@parent","@member",ordinal,value__present,
                                       value__Label) VALUES (1,?,?,?,?,?,?,?)"""
        for row in [
            ("west", 1, 0, "", 0, 1, "oak"),
            ("west", 2, 1, "Children", 0, 1, "elm"),
            ("west", 3, 1, "Choices", 0, 0, None),
            ("west", 4, 2, "Children", 4, 1, "ash"),
            ("east", 1, 0, "", 0, 1, "pine"),
        ]:
            db.execute(put, row)
        db.execute(
            """INSERT INTO Tree__Root__value__Tags(owner__owner__Id,owner__owner__Zone,"owner__@node",
                                                         ordinal,value) VALUES (1,'west',4,0,'green')"""
        )
        traversal = """WITH RECURSIVE branch(id,label,depth) AS (
            SELECT "@node",value__Label,0 FROM Tree__Root WHERE owner__Zone='west' AND "@parent"=0
            UNION ALL SELECT n."@node",n.value__Label,b.depth+1 FROM Tree__Root n JOIN branch b
                ON n."@parent"=b.id WHERE n.owner__Zone='west')
            SELECT label,depth FROM branch ORDER BY depth,id"""
        assert db.execute(traversal).fetchall() == [("oak", 0), ("elm", 1), (None, 1), ("ash", 2)]
        # Even a deferred import cannot reparent a root beneath its own grandchild.
        db.execute("PRAGMA defer_foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute("""UPDATE Tree__Root SET "@parent"=4, "@member"='Children'
                          WHERE owner__Zone='west' AND "@node"=1""")
        db.commit()
        assert db.execute(traversal).fetchall() == [("oak", 0), ("elm", 1), (None, 1), ("ash", 2)]
        for invalid in [
            ("west", 8, 5, "Children", 1, 1, "orphan"),
            ("east", 8, 2, "Children", 1, 1, "foreign"),
            ("west", 8, 3, "Children", 0, 1, "null mom"),
            ("west", 8, 1, "Children", 0, 1, "dup slot"),
            ("west", 8, 0, "", 0, 1, "dup root"),
            ("west", 8, 1, "Unknown", 2, 1, "unknown"),
            ("west", 8, 0, "Choices", 2, 0, None),
            ("west", 8, 1, "Children", 2, 0, None),
            ("west", 8, 0, "", 2, 0, None),
            ("west", 8, 1, "Children", -1, 1, "ordinal"),
            ("west", 8, 8, "Children", 0, 1, "cycle"),
            ("west", 8, 1, "Children", 2, 1, "too long!"),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(put, invalid)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """UPDATE Tree__Root SET value__present=0,value__Label=NULL,"@member"='Choices',ordinal=7
                          WHERE owner__Zone='west' AND "@node"=2"""
            )
        db.execute("""DELETE FROM Tree__Root WHERE owner__Zone='west' AND "@node"=2""")
        assert db.execute(traversal).fetchall() == [("oak", 0), (None, 1)]
        assert db.execute("SELECT count(*) FROM Tree__Root__value__Tags").fetchone() == (0,)
        db.execute("DELETE FROM Tree WHERE Zone='west'")
        assert db.execute("SELECT value__Label FROM Tree__Root").fetchall() == [("pine",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("root_nullable", ["false", "true"])
def test_required_descendants_and_deferred_import(root_nullable: str) -> None:
    sql, report = recipe(nullable=root_nullable, choices_nullable="false")
    assert report["collections"][0]["recursion"]["root_nullable_items"] is (root_nullable == "true")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Tree VALUES (4,'north')")
        db.execute("PRAGMA defer_foreign_keys=ON")
        fields = 'owner__Id,owner__Zone,"@node","@parent","@member",ordinal,value__Label'
        values = "4,'north',?,?,?,?,?"
        if root_nullable == "true":
            fields += ",value__present"
            values += ",1"
            db.execute(
                """INSERT INTO Tree__Root(owner__Id,owner__Zone,"@node",ordinal) VALUES (4,'north',9,1)"""
            )
        put = f"INSERT INTO Tree__Root({fields}) VALUES ({values})"
        db.execute(put, (6, 1, "Choices", 0, "child"))
        db.execute(put, (1, 0, "", 0, "root"))
        db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(put, (2, 4, "Children", 0, "cycle"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(put, (10, 1, "Children", 0, None))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_inline_optional_root_owns_recursive_collections_at_any_depth() -> None:
    sql, report = recipe(root="F.Node", nullable="true")
    recursive = [entry for entry in report["collections"] if "recursion" in entry]
    assert [entry["property"] for entry in recursive] == ["Root/Children", "Root/Choices"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for collection in recursive:
            parent = collection["parent_presence_column"]
            child = collection["owner_presence_column"]
            assert parent == "Root__present"
            fk = db.execute(f"""PRAGMA foreign_key_list("{collection['collection_table']}")""")
            reported = collection["owner_reference"]
            assert reported == [("owner__Id", "Id"), ("owner__Zone", "Zone"), (child, parent)]
            assert [(row[3], row[4]) for row in fk if row[2] == "Tree"] == reported
        db.execute("INSERT INTO Tree(Id,Zone) VALUES (1,'north')")
        put = """INSERT INTO Tree__Root__Children(owner__Id,owner__Zone,"@node","@parent","@member",ordinal,
                    value__present,value__Label) VALUES (1,'north',?,?,?,0,1,'node')"""
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(put, (1, 0, ""))
        db.execute("UPDATE Tree SET Root__present=1,Root__Label='root'")
        db.execute(put, (1, 0, ""))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Tree SET Root__present=0,Root__Label=NULL")
        db.executemany(put, ((n, n - 1, "Children") for n in range(2, 81)))
        count = "SELECT count(*) FROM Tree__Root__Children"
        assert db.execute(count).fetchone() == (80,)
        db.execute("DELETE FROM Tree")
        assert db.execute(count).fetchone() == (0,)
