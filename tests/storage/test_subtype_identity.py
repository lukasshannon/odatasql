"""A stored entity occupies a single inheritance chain within its entity set."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog" Alias="C">
    <ComplexType Name="Location"><Property Name="Code" Type="Edm.String" Nullable="false"/></ComplexType>
    <EntityType Name="Record"><Key><PropertyRef Name="Site/Code" Alias="Zone"/><PropertyRef Name="Id"/></Key>
      <Property Name="Site" Type="C.Location" Nullable="false"/>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="zone" Type="Edm.String"/>
    </EntityType>
    <EntityType Name="New" BaseType="C.Record"><Property Name="Label" Type="Edm.String"/></EntityType>
    <EntityType Name="Old" BaseType="C.Record"/>
    <EntityType Name="Scheduled" BaseType="C.Record"/>
    <EntityType Name="Print" BaseType="C.New"><Property Name="Tags" Type="Collection(Edm.String)"/></EntityType>
    <EntityType Name="Audio" BaseType="C.New"/>
    <EntityContainer Name="Library"><EntitySet Name="Main" EntityType="C.Record"/>
      <EntitySet Name="Archive" EntityType="C.Record"/></EntityContainer>
  </Schema></DataServices></Edmx>"""

MAIN = "Catalog.Library/Main"
ARCHIVE = "Catalog.Library/Archive"


def compile_xml() -> tuple[str, MappingReport]:
    model = Model(METADATA)
    return compile_model(model, model.relationships())


def add_record(db: sqlite3.Connection, origin: str, zone: str, number: int) -> None:
    # The root's structural property "zone" collides with the key alias in SQLite.
    db.execute('INSERT INTO Record("@set",Zone__2,Id) VALUES (?,?,?)', (origin, zone, number))


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    ddl, _ = compile_xml()
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(ddl)
        yield connection


def test_cli_preserves_the_full_key_in_each_sibling_check(tmp_path: Path) -> None:
    source = tmp_path / "catalog.edmx"
    source.write_text(METADATA)
    out = tmp_path / "recipe"
    subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(out)], check=True
    )
    report = json.loads((out / "mapping.json").read_bytes())
    assert report["exclusive_subtypes"] == {
        "Catalog.Record": ["Catalog.New", "Catalog.Old", "Catalog.Scheduled"],
        "Catalog.New": ["Catalog.Print", "Catalog.Audio"],
    }
    assert report["entities"]["Catalog.Print"]["write_tables"] == ["Record", "New", "Print"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        for key in ((MAIN, "east", 1), (ARCHIVE, "east", 1), (MAIN, "west", 1), (MAIN, "east", 2)):
            add_record(db, *key)
        db.execute('INSERT INTO New("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
        db.execute('INSERT INTO Print("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
        db.executemany(
            'INSERT INTO Old("@set",Zone,Id) VALUES (?,?,?)',
            [(ARCHIVE, "east", 1), (MAIN, "west", 1), (MAIN, "east", 2)],
        )
        for table in ("Old", "Scheduled", "Audio"):
            with pytest.raises(sqlite3.IntegrityError, match="sibling type"):
                db.execute(
                    f'INSERT INTO "{table}"("@set",Zone,Id) VALUES (?,?,?)', (MAIN, "east", 1)
                )
        with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
            db.execute('UPDATE Old SET "@set"=? WHERE "@set"=?', (MAIN, ARCHIVE))
        with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
            db.execute("UPDATE Old SET Zone='east' WHERE Zone='west'")
        db.execute("UPDATE New SET Label='edited'")
        rows = db.execute(
            'SELECT "@type", Zone__2, Id FROM "@subtypes/Record" WHERE "@set"=? ORDER BY Id,Zone__2',
            (MAIN,),
        ).fetchall()
        assert rows == [("New", "east", 1), ("Old", "west", 1), ("Old", "east", 2)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_key_updates_and_conflict_clauses_cannot_fork_a_branch(db: sqlite3.Connection) -> None:
    for i in range(1, 5):
        add_record(db, MAIN, "east", i)
    db.execute('INSERT INTO Old("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    db.execute('INSERT INTO New("@set",Zone,Id) VALUES (?,?,2)', (MAIN, "east"))
    for sql in (
        "UPDATE New SET Id=1",
        "UPDATE OR REPLACE New SET Id=1",
        'INSERT OR REPLACE INTO New("@set",Zone,Id) SELECT "@set",Zone,Id FROM Old',
        'INSERT INTO New("@set",Zone,Id) SELECT "@set",Zone,Id FROM New WHERE true '
        "ON CONFLICT DO UPDATE SET Id=1",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
            db.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
        db.execute(
            'INSERT INTO Scheduled("@set",Zone,Id) VALUES (?,?,3),(?,?,1)',
            (MAIN, "east", MAIN, "east"),
        )
    assert db.execute("SELECT Id FROM Scheduled").fetchall() == []
    assert db.execute("SELECT Id FROM New").fetchall() == [(2,)]
    assert db.execute("SELECT Id FROM Old").fetchall() == [(1,)]


def test_delete_and_replace_branch_cascades_descendants_and_preserves_other_sets(
    db: sqlite3.Connection,
) -> None:
    for origin in (MAIN, ARCHIVE):
        add_record(db, origin, "east", 1)
        db.execute('INSERT INTO New("@set",Zone,Id) VALUES (?,?,1)', (origin, "east"))
        db.execute('INSERT INTO Print("@set",Zone,Id) VALUES (?,?,1)', (origin, "east"))
        db.execute(
            'INSERT INTO Print__Tags("owner__@set",owner__Zone,owner__Id,ordinal,value) VALUES (?,?,1,0,?)',
            (origin, "east", "title"),
        )
    db.execute('DELETE FROM New WHERE "@set"=?', (MAIN,))
    db.execute('INSERT INTO Scheduled("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    assert db.execute('SELECT "@set" FROM Print').fetchall() == [(ARCHIVE,)]
    assert db.execute('SELECT "owner__@set" FROM Print__Tags').fetchall() == [(ARCHIVE,)]
    assert db.execute("SELECT count(*) FROM Record").fetchone() == (2,)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_hierarchy_wider_than_one_sqlite_compound_select() -> None:
    siblings = "".join(f'<EntityType Name="Variant{i}" BaseType="C.Record"/>' for i in range(501))
    model = Model(METADATA.replace('<EntityType Name="New"', siblings + '<EntityType Name="New"'))
    ddl, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        add_record(db, MAIN, "east", 1)
        db.execute('INSERT INTO Variant500("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
        with pytest.raises(sqlite3.IntegrityError, match="sibling type"):
            db.execute('INSERT INTO Variant0("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
        types = db.execute(
            'SELECT "@type" FROM "@subtypes/Record" WHERE "@set"=? AND Zone__2=? AND Id=1',
            (MAIN, "east"),
        ).fetchall()
        assert types == [("Variant500",)]


def test_concurrent_connections_cannot_claim_different_branches(tmp_path: Path) -> None:
    ddl, _ = compile_xml()
    path = tmp_path / "catalog.sqlite"
    with (
        closing(sqlite3.connect(path)) as first,
        closing(sqlite3.connect(path, timeout=0)) as second,
    ):
        first.executescript(ddl)
        second.execute("PRAGMA foreign_keys=ON")
        add_record(first, MAIN, "east", 1)
        first.commit()
        first.execute('INSERT INTO Old("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
        insert = 'INSERT INTO New("@set",Zone,Id) VALUES (?,?,1)'
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            second.execute(insert, (MAIN, "east"))
        second.rollback()
        first.commit()
        with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
            second.execute(insert, (MAIN, "east"))
        assert second.execute("SELECT Id FROM New").fetchall() == []


def test_deferred_foreign_keys_allow_leaf_first_loading_but_still_require_one_chain(
    db: sqlite3.Connection,
) -> None:
    db.execute("BEGIN")
    db.execute("PRAGMA defer_foreign_keys=ON")
    db.execute('INSERT INTO Audio("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    db.execute('INSERT INTO Old("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    add_record(db, MAIN, "east", 1)
    with pytest.raises(sqlite3.IntegrityError, match="sibling type of Record"):
        db.execute('INSERT INTO New("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        db.commit()
    db.execute("DELETE FROM Old")
    db.execute('INSERT INTO New("@set",Zone,Id) VALUES (?,?,1)', (MAIN, "east"))
    db.commit()
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
