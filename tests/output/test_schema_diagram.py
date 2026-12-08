"""Exercise key membership and schema details that a logical EDM-only diagram misses."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.render.diagram import schema_diagram
from odatasql.sqlite.render.html_view import schema_html


def test_table_with_overlapping_composite_keys_generated_columns_and_a_self_reference() -> None:
    sql = """
        CREATE TABLE Parent (a TEXT NOT NULL, b INTEGER NOT NULL, PRIMARY KEY (b, a));
        CREATE TABLE Child (id INTEGER PRIMARY KEY, parent_a TEXT, other_a TEXT,
            parent_b INTEGER GENERATED ALWAYS AS (length(parent_a)) STORED,
            previous INTEGER REFERENCES Child(id),
            FOREIGN KEY (parent_b, parent_a) REFERENCES Parent(b, a) ON DELETE CASCADE,
            FOREIGN KEY (parent_b, other_a) REFERENCES Parent(b, a));
        CREATE VIEW ChildIds AS SELECT id FROM Child;
    """
    diagram = schema_diagram(sql, {})
    nodes = [line for line in diagram.splitlines() if '["<b>' in line]
    child, view, parent = nodes
    assert "<b>Child</b>" in child and "<b>ChildIds</b>" in view and "<b>Parent</b>" in parent
    assert "<b>PK1</b> · b · INTEGER" in parent and "<b>PK2</b> · a · TEXT" in parent
    assert "<b>FK1.1 / FK2.1</b> · parent_b · INTEGER? · generated" in child
    assert "FK1 · parent_b, other_a → b, a" in diagram
    assert "FK2 · parent_b, parent_a → b, a · on delete cascade" in diagram
    assert 'n0 -->|"FK3 · previous → id"| n0' in diagram
    assert diagram.count("-->") == 3
    assert "<br/>id · INTEGER" in view


def test_reports_show_stored_nullability_of_integer_primary_keys() -> None:
    sql = """
        CREATE TABLE AutoKey (generated_id INTEGER PRIMARY KEY);
        CREATE TABLE IndexedKey (optional_id INTEGER PRIMARY KEY DESC);
        CREATE TABLE CompositeKey (a INTEGER, b TEXT, PRIMARY KEY (a, b));
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        for table in ("AutoKey", "IndexedKey", "CompositeKey"):
            db.execute(f"INSERT INTO {table} DEFAULT VALUES")
        assert db.execute("SELECT generated_id FROM AutoKey").fetchone()[0] == 1
        assert db.execute("SELECT optional_id FROM IndexedKey").fetchone()[0] is None
        assert tuple(db.execute("SELECT * FROM CompositeKey").fetchone()) == (None, None)
        html = schema_html(db, None, {})
    diagram = schema_diagram(sql, {})
    assert "generated_id · INTEGER?" not in diagram
    assert "generated_id · INTEGER" in diagram
    assert "optional_id · INTEGER?" in diagram and "a · INTEGER?" in diagram
    assert "<code>generated_id</code> INTEGER</li>" in html
    assert "<code>optional_id</code> INTEGER · nullable</li>" in html


def test_implicit_foreign_key_targets_follow_parent_primary_key_order() -> None:
    sql = """
        CREATE TABLE Parent (a TEXT, b INTEGER, PRIMARY KEY (b, a));
        CREATE TABLE Child (x INTEGER, y TEXT, FOREIGN KEY (x, y) REFERENCES Parent);
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, None, {})
    assert "<code>(b, a)</code>" in html
    assert "x, y → b, a" in schema_diagram(sql, {})


def test_reports_show_foreign_key_actions_applied_by_sqlite() -> None:
    sql = """
        PRAGMA foreign_keys = ON;
        CREATE TABLE Parent (id INTEGER PRIMARY KEY);
        CREATE TABLE Child (parent INTEGER REFERENCES Parent(id)
            ON UPDATE CASCADE ON DELETE SET NULL);
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, None, {})
        db.executescript("INSERT INTO Parent VALUES (1); INSERT INTO Child VALUES (1);")
        db.execute("UPDATE Parent SET id=2")
        assert db.execute("SELECT parent FROM Child").fetchone()[0] == 2
        db.execute("DELETE FROM Parent")
        assert db.execute("SELECT parent FROM Child").fetchone()[0] is None
    actions = "on update cascade · on delete set null"
    assert actions in html and actions in schema_diagram(sql, {})


def test_foreign_key_links_follow_sqlite_identifier_case_rules() -> None:
    sql = """
        CREATE TABLE "ÄParent" (id INTEGER PRIMARY KEY);
        CREATE TABLE "äParent" (id INTEGER PRIMARY KEY);
        CREATE TABLE Child (id INTEGER REFERENCES "äPARENT"(id));
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, None, {})
    assert '<a href="#t2"><code>äParent</code></a>' in html
    assert 'n0 -->|"FK1 · id → id"| n2' in schema_diagram(sql, {})


def test_explicit_foreign_keys_display_declared_column_names_in_reference_order() -> None:
    sql = """
        PRAGMA foreign_keys = ON;
        CREATE TABLE Parent (ÄId TEXT, äId TEXT, UNIQUE (äId, ÄId));
        CREATE TABLE Child (FirstId TEXT, SecondId TEXT,
            FOREIGN KEY (firstid, secondid) REFERENCES parent(äID, ÄID));
        INSERT INTO Parent VALUES ('A', 'B');
        INSERT INTO Child VALUES ('B', 'A');
    """
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, None, {})
    assert "<code>(äId, ÄId)</code>" in html
    assert "FirstId, SecondId → äId, ÄId" in schema_diagram(sql, {})


def test_reports_identify_missing_explicit_target_column() -> None:
    sql = "CREATE TABLE P (Name TEXT UNIQUE); CREATE TABLE C (Ref TEXT REFERENCES P(Missing));"
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        with pytest.raises(
            ValueError, match=r"C: foreign key references missing column P\.Missing"
        ):
            schema_html(db, None, {})
    with pytest.raises(ValueError, match=r"C: foreign key references missing column P\.Missing"):
        schema_diagram(sql, {})


def test_names_and_defaults_remain_inside_mermaid_labels() -> None:
    sql = """CREATE TABLE "end" ("odd""name" TEXT DEFAULT '<tag>|```&#35;%%');"""
    diagram = schema_diagram(sql, {})
    assert "n0[" in diagram and "<b>end</b>" in diagram
    assert "odd#34;name" in diagram and "<tag>" not in diagram
    assert "#60;tag#62;#124;#96;#96;#96;#38;#35;35;#37;#37;" in diagram
    assert diagram.count("```") == 2


def test_source_mapping_distinguishes_inherited_rows_from_physical_sql_nodes() -> None:
    sql = "CREATE TABLE Base(id TEXT PRIMARY KEY); CREATE TABLE Product(id TEXT PRIMARY KEY);"
    report = {
        "entities": {"Market.Product": {"table": "Product", "write_tables": ["Base", "Product"]}}
    }
    declarations, storage = schema_diagram(sql, report).split("## SQLite tables and foreign keys")
    assert (
        "Entity type <code>Market.Product</code> | Joined tables <code>Base</code> + <code>Product</code>"
        in declarations
    )
    assert "Market.Product" not in storage
    assert "<b>Product</b><br/>SQLite table" in storage


def test_empty_recipe_has_a_readable_diagram_document() -> None:
    assert "This recipe declares no tables or views." in schema_diagram("BEGIN; COMMIT;", {})


def test_dataverse_diagram_links_each_choice_column_to_its_scoped_values(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/dataverse-choices/capture"
    report = compile_recipe(example, tmp_path / "recipe")
    diagram = (tmp_path / "recipe/schema.md").read_text(encoding="utf8")
    nodes = {
        line.split("<b>", 1)[1].split("</b>", 1)[0]: line.split("[", 1)[0].strip()
        for line in diagram.splitlines()
        if '["<b>' in line
    }
    for field in ("ripeness", "color", "uses"):
        source = report["choices"]["storage"]["Demo.apple"][field]
        suffix = " (each selected code)" if field == "uses" else ""
        edge = f'{nodes[source["table"]]} -. "{source["column"]}{suffix} → value (Demo.apple.{field} Choice lookup)" .-> {nodes["@choice/values"]}'
        assert edge in diagram
    assert diagram.count("-->") == report["summary"]["sqlite_foreign_keys"]
