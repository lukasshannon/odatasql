"""Compile both catalog examples and check recovery from interrupted recipe publication."""

import json
import sqlite3
from pathlib import Path

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

ROOT = Path(__file__).resolve().parents[2]


def compile_fixture(
    path: str | Path, index: dict | None = None
) -> tuple[sqlite3.Connection, str, MappingReport]:
    model = Model((ROOT / path).read_bytes())
    sql, report = compile_model(model, model.relationships(index))
    db = sqlite3.connect(":memory:")
    db.executescript(sql)
    return db, sql, report


def test_v4_inheritance_decimal_and_navigation() -> None:
    db, _, _ = compile_fixture("examples/catalog-v4/metadata.edmx")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO Item(Id) VALUES ('s')")
    db.execute("INSERT INTO Record VALUES ('s')")
    db.execute(
        "INSERT INTO Item(Id,Amount,Details__present,Details__Label) VALUES ('s','123456789.123',1,'fragile')"
    )
    assert db.execute("SELECT Amount, typeof(Amount) FROM Item").fetchone() == (
        "123456789.123",
        "text",
    )
    for value in ("1.2345", "1234567890", "--12", "1e2", "12..3", ""):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Amount=?", (value,))
    insert = """INSERT INTO Purchase(Id,ItemId,"@set") VALUES (?,?,'Example.Service/Purchases')"""
    db.execute(insert, (1, "s"))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(insert, (2, "missing"))


def test_optional_scoped_purchase_reference_requires_both_columns() -> None:
    db, _, _ = compile_fixture("examples/catalog-v4/metadata.edmx")
    try:
        db.executescript((ROOT / "examples/catalog-v4/rows.sql").read_text(encoding="utf8"))
        update = 'UPDATE Comment SET "Other.Comment.Purchase_@set"=?, "Other.Comment.Purchase_Id"=?'
        scope = "Example.Service/Purchases"
        for partial in ((None, 10), (scope, None)):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(update, partial)
        db.execute(update, (None, None))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(update, (scope, 11))
        db.execute(update, (scope, 10))
    finally:
        db.close()


def test_v3_required_inferred_self_reference() -> None:
    db, _, report = compile_fixture("examples/catalog-v3/metadata.edmx")
    assert len(report["relationships"]) == 2
    db.execute("INSERT INTO Item VALUES (1)")
    db.execute('INSERT INTO Purchase(Id,ItemId,"Example.Archive_Id") VALUES (2,1,2)')
    with pytest.raises(sqlite3.IntegrityError):
        db.execute('UPDATE Purchase SET "Example.Archive_Id"=42')
    db.execute('UPDATE Purchase SET "Example.Archive_Id"=2')


def test_cascade_follows_the_principal_when_v3_roles_are_reordered() -> None:
    import xml.etree.ElementTree as ET

    model = Model((ROOT / "examples/catalog-v3/metadata.edmx").read_bytes())
    association = model.elements["Example.Archive"]
    principal = association.find("{*}End[@Role='Source']")
    assert principal is not None
    association.remove(principal)
    association.append(principal)
    namespace, _, _ = principal.tag.rpartition("}")
    ET.SubElement(principal, namespace + "}OnDelete", Action="Cascade")
    sql, _ = compile_model(model, model.relationships())
    db = sqlite3.connect(":memory:")
    db.executescript(sql)
    assert any(
        row[2] == "Purchase" and row[6] == "CASCADE"
        for row in db.execute("PRAGMA foreign_key_list(Purchase)")
    )


@pytest.mark.parametrize("persistent", [False, True])
def test_publish_retries_a_locked_staging_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    from odatasql.sqlite.__main__ import publish

    out = tmp_path / "recipe"
    original_sql = "CREATE TABLE original(id INTEGER PRIMARY KEY)"
    replacement_sql = "CREATE TABLE replacement(id INTEGER PRIMARY KEY)"
    publish(out, original_sql, {"version": 1})
    original_diagram = (out / "schema.md").read_bytes()
    rename = Path.rename
    attempts = []

    def locked(path: Path, destination: Path) -> Path:
        if path.name == "new":
            attempts.append(path)
            if persistent or len(attempts) == 1:
                error = PermissionError("locked staging directory")
                error.winerror = 5
                raise error
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", locked)
    if persistent:
        with pytest.raises(PermissionError, match="locked staging directory"):
            publish(out, replacement_sql, {"version": 2})
    else:
        publish(out, replacement_sql, {"version": 2})
    assert ((out / "schema.md").read_bytes() == original_diagram) == persistent
    assert 1 < len(attempts) <= 10
    assert (out / "schema.sql").read_text() == (original_sql if persistent else replacement_sql)
    assert json.loads((out / "mapping.json").read_text()) == {"version": 1 if persistent else 2}


@pytest.mark.parametrize("interrupt_on", ["backup", "install", "restore"])
def test_cancelled_publication_keeps_the_previous_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt_on: str
) -> None:
    from odatasql.sqlite.recipe import publish

    out = tmp_path / "recipe"
    publish(out, "CREATE TABLE original(id INTEGER PRIMARY KEY)", {"revision": 1})
    expected = {p.name: p.read_bytes() for p in out.iterdir()}
    rename = Path.rename

    def interrupt(path: Path, destination: Path) -> Path:
        if path == out and interrupt_on == "backup":
            rename(path, destination)
            raise KeyboardInterrupt
        if path.name == "new":
            if interrupt_on == "install":
                raise KeyboardInterrupt
            raise OSError("cannot install")
        if path.name == "previous" and interrupt_on == "restore":
            raise KeyboardInterrupt
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        publish(out, "CREATE TABLE replacement(id INTEGER PRIMARY KEY)", {"revision": 2})
    previous = next(tmp_path.glob("*/previous")) if interrupt_on == "restore" else out
    assert {p.name: p.read_bytes() for p in previous.iterdir()} == expected


@pytest.mark.parametrize("restore_fails", [False, True])
def test_failed_publish_preserves_previous_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restore_fails: bool
) -> None:
    from odatasql.sqlite.__main__ import publish

    out = tmp_path / "recipe"
    publish(out, "CREATE TABLE previous(id INTEGER PRIMARY KEY)", {"revision": 1})
    rename = Path.rename

    def fail_rename(path: Path, destination: Path) -> Path:
        if path.name == "new" or (path.name == "previous" and restore_fails):
            raise PermissionError("simulated rename failure")
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_rename)
    with pytest.raises(OSError) as error:
        publish(out, "CREATE TABLE replacement(id INTEGER PRIMARY KEY)", {"revision": 2})
    previous = next(tmp_path.glob("*/previous")) if restore_fails else out
    if restore_fails:
        assert str(previous) in str(error.value)
    assert (previous / "schema.sql").read_text() == "CREATE TABLE previous(id INTEGER PRIMARY KEY)"
    assert json.loads((previous / "mapping.json").read_text()) == {"revision": 1}
