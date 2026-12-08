"""Exercise the public command line and the self-contained offline examples."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def cli(*arguments: str) -> str:
    return subprocess.run(
        [sys.executable, "-m", "odatasql", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout


def test_help_lists_workflow_and_each_commands_options() -> None:
    help_text = cli()
    assert help_text == cli("--help")
    assert (
        "  odatasql capture --service-url https://example.org/odata/ --mode check --out capture\n"
        "  odatasql compile capture --out recipe"
    ) in help_text
    assert "  odatasql compile metadata.edmx --out recipe" in help_text.splitlines()
    assert "recipe/schema.html" in help_text
    for command, option in (
        ("capture", "--service-url"),
        ("inspect", "--tag"),
        ("compile", "--reference"),
    ):
        assert command in help_text
        options = " ".join(cli(command, "--help").split())
        assert option in options
        if command == "capture":
            assert "$top=0" in options
            assert "default: full" in options
            assert "either capture mode" in options


@pytest.mark.parametrize(
    ("example", "source", "query", "count"),
    [
        (
            "catalog-v3",
            "metadata.edmx",
            "SELECT count(*) FROM Purchase JOIN Item ON Item.Id=Purchase.ItemId",
            1,
        ),
        ("catalog-v4", "metadata.edmx", "SELECT count(*) FROM Item__Tags", 1),
    ],
)
def test_offline_example_builds_and_loads_rows(
    example: str, source: str, query: str, count: int, tmp_path: Path
) -> None:
    directory = ROOT / "examples" / example
    cli("compile", str(directory / source), "--out", str(tmp_path / "recipe"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((tmp_path / "recipe/schema.sql").read_text(encoding="utf8"))
        db.executescript((directory / "rows.sql").read_text(encoding="utf8"))
        assert db.execute(query).fetchone() == (count,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_dataverse_example_resolves_labels_offline(tmp_path: Path) -> None:
    """Resolve the same code per property and keep unlabeled and unset choices."""
    example = ROOT / "examples/dataverse-choices"
    cli("compile", str(example / "capture"), "--out", str(tmp_path))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((tmp_path / "schema.sql").read_text(encoding="utf8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf8"))
        assert db.execute((example / "labels.sql").read_text(encoding="utf8")).fetchall() == [
            (1, 2, "Mûre", 2, "Rouge"),
            (2, 7, None, 2, "Rouge"),
            (3, None, None, None, None),
        ]
    assert "Mûre (LCID 1036)" in (tmp_path / "schema.html").read_text(encoding="utf8")


def test_current_purchase_query_preserves_unnamed_states_and_optional_relationships() -> None:
    catalog = ROOT / "examples/catalog-v4"
    query = (catalog / "current-purchase.sql").read_text(encoding="utf8")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((catalog / "recipe/schema.sql").read_text(encoding="utf8"))
        db.executescript((catalog / "rows.sql").read_text(encoding="utf8"))
        assert db.execute(query).fetchall() == [
            (10, "book", "4.250", "Open", "Paperback", "fiction", 1)
        ]
        db.execute("UPDATE Item SET State = 73")
        db.execute("DELETE FROM Comment")
        db.execute("DELETE FROM Item__Tags")
        assert db.execute(query).fetchall() == [
            (10, "book", "4.250", "73", "Paperback", None, None)
        ]


def test_recursive_outline_query_returns_scoped_document_order(tmp_path: Path) -> None:
    """Traverse every section once, including siblings with nonconsecutive ordinals."""
    example = ROOT / "examples/recursive-outline"
    cli("compile", str(example / "metadata.edmx"), "--out", str(tmp_path))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((tmp_path / "schema.sql").read_text(encoding="utf8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf8"))
        assert db.execute((example / "read-outline.sql").read_text(encoding="utf8")).fetchall() == [
            ("guide", "en", 0, "Getting started"),
            ("guide", "en", 1, "Install"),
            ("guide", "en", 2, "Requirements"),
            ("guide", "en", 1, "Run"),
            ("guide", "en", 0, "Reference"),
            ("guide", "fr", 0, "Installation"),
            ("guide", "fr", 1, "Prérequis"),
        ]


def test_message_severity_compiles_from_a_local_vocabulary(tmp_path: Path) -> None:
    example = ROOT / "examples/message-severity"
    cli(
        "compile",
        str(example / "metadata.edmx"),
        "--reference",
        "Severity.xml",
        str(example / "Severity.xml"),
        "--out",
        str(tmp_path),
    )
    mapping = json.loads((tmp_path / "mapping.json").read_bytes())
    target = "Diagnostics.Values.MessageSeverity"
    assert {"target": target, "table": "Message", "column": "Severity"} in mapping["allowed_values"]
    literals = mapping["allowed_value_domains"][target]["literals"]
    assert [item["text"] for item in literals] == ["success", "info", "warning", "error"]
    html = (tmp_path / "schema.html").read_text(encoding="utf-8")
    for item in literals:
        assert f'&quot;{item["text"]}&quot;</code> · {item["description"]}' in html
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((tmp_path / "schema.sql").read_text(encoding="utf-8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf-8"))
        assert db.execute("SELECT Severity FROM Message ORDER BY Id").fetchall() == [
            (item["text"],) for item in literals
        ]
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("INSERT INTO Message VALUES (5, 'critical')")
