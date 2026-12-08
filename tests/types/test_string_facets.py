"""Check generated SQL against Unicode code-point length and ASCII membership."""

import sqlite3
from contextlib import closing
from itertools import product
from pathlib import Path

import pytest

from odatasql.schema.namespaces import LEGACY, MODERN
from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(properties: str, declarations: str = "", *, legacy: bool = False) -> str:
    edm = LEGACY + "2009/11/edm" if legacy else MODERN + "edm"
    edmx = LEGACY + "2007/06/edmx" if legacy else MODERN + "edmx"
    model = Model(f"""<Edmx xmlns="{edmx}"><DataServices><Schema xmlns="{edm}" Namespace="Demo">
        {declarations}<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}
        </EntityType></Schema></DataServices></Edmx>""")
    return compile_model(model, [])[0]


def accepts(db: sqlite3.Connection, column: str, value: SQLiteValue) -> bool:
    try:
        db.execute(f"UPDATE Item SET {column}=?", (value,))
    except sqlite3.IntegrityError:
        return False
    (stored,) = db.execute(f"SELECT {column} FROM Item").fetchone()
    assert stored == value
    return True


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_unicode_facets_match_python_on_writes(encoding: str) -> None:
    ddl = recipe(
        """
        <Property Name="Bounded" Type="Edm.String" MaxLength="3"/>
        <Property Name="Fixed" Type="Edm.String" MaxLength="3" FixedLength="true"/>
        <Property Name="AsciiText" Type="Edm.String" Unicode="false"/>""",
        legacy=True,
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(ddl)
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        values = [
            None,
            "",
            "a\0b",
            "a\0bc",
            "abc\0",
            "a" + "\0" * 9,
            "é\0β",
            "😀",
            "e\u0301",
            "\0\\u0000",
            "\0\\\\u0000",
            '\0\\"\\n',
            "\r\t\b\n",
            "\0\U0010ffff",
            "".join(map(chr, range(128))),
            "\0\x80",
            "\0\x7f",
            "\u2028",
            "\u2029",
        ]
        values.extend("".join(chars) for chars in product(("X", "\0", "\\", "😀"), repeat=3))
        for value in values:
            assert accepts(db, "Bounded", value) == (value is None or len(value) <= 3)
            assert accepts(db, "Fixed", value) == (value is None or len(value) == 3)
            assert accepts(db, "AsciiText", value) == (value is None or value.isascii())


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_ascii_at_storage_chunk_boundaries_and_across_another_connection(
    tmp_path: Path, encoding: str
) -> None:
    path = tmp_path / "rows.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(recipe('<Property Name="Code" Type="Edm.String" Unicode="false"/>'))
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        for offset in (1, 31, 32, 33, 63, 64, 65, 32768):
            prefix = "\0" + "x" * (offset - 1)
            db.execute("INSERT INTO Item VALUES (?,?)", (offset, prefix + "\x7f"))
            for ending in ("\x80", "Ā", "😀"):
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("UPDATE Item SET Code=? WHERE Id=?", (prefix + ending, offset))
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO Item VALUES (-1,?)", (prefix + ending,))


def test_escaped_literals_next_to_nul_count_at_the_exact_boundary() -> None:
    strings = ["\0\\u0000", "\0\\\\u0000", '\x01"\\\\\0\0', "😀\0e\u0301"]
    for value in strings:
        ddl = recipe(f'<Property Name="Label" Type="Edm.String" MaxLength="{len(value)}"/>')
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(ddl)
            db.execute("INSERT INTO Item(Id) VALUES (1)")
            assert accepts(db, "Label", value)
            assert not accepts(db, "Label", value + "\0")


def test_alias_facets_apply_to_complex_members_collection_items_and_defaults() -> None:
    types = """<TypeDefinition Name="Code" UnderlyingType="Edm.String" Unicode="false"/>
        <ComplexType Name="Address"><Property Name="Code" Type="Demo.Code" MaxLength="2"/></ComplexType>"""
    properties = """<Property Name="Address" Type="Demo.Address" Nullable="false"/>
        <Property Name="Tags" Type="Collection(Demo.Code)" MaxLength="2" Nullable="false"/>"""
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(recipe(properties, types))
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        assert accepts(db, "Address__Code", "A\0")
        db.execute("INSERT INTO Item__Tags VALUES (1,0,?)", ("\0Z",))
        for text in ("\0é", "\0AB"):
            assert not accepts(db, "Address__Code", text)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Item__Tags SET value=?", (text,))
    with pytest.raises(ValueError, match="DefaultValue violates"):
        recipe('<Property Name="Code" Type="Demo.Code" DefaultValue="é"/>', types)


@pytest.mark.parametrize(
    "definition, facets, error",
    [
        ("Edm.String", 'Unicode="maybe"', "Unicode"),
        ("Edm.String", 'MaxLength="four"', "MaxLength"),
        ("Edm.String", 'MaxLength="-2"', "MaxLength"),
        ("Edm.String", 'MaxLength="0"', "MaxLength"),
        ("Edm.Binary", 'Unicode="false"', "Unicode"),
        ("Edm.Int32", 'MaxLength="1"', "MaxLength"),
        ("Demo.Code", 'Unicode="true"', "already specified"),
        ("Demo.Code", 'MaxLength="9"', "already specified"),
    ],
)
def test_compiler_reports_invalid_or_respecified_facets(
    definition: str, facets: str, error: str
) -> None:
    types = (
        '<TypeDefinition Name="Code" UnderlyingType="Edm.String" MaxLength="2" Unicode="false"/>'
    )
    with pytest.raises(ValueError, match=error):
        recipe(f'<Property Name="Code" Type="{definition}" {facets}/>', types)


@pytest.mark.parametrize("legacy,unbounded", [(False, "max"), (True, "Max")])
def test_unbounded_text_keeps_ascii_rule_and_binary_lengths_count_octets(
    legacy: bool, unbounded: str
) -> None:
    ddl = recipe(
        f"""<Property Name="Code" Type="Edm.String" MaxLength="{unbounded}" Unicode="false"/>
        <Property Name="Bytes" Type="Edm.Binary" MaxLength="2"/>""",
        legacy=legacy,
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        assert accepts(db, "Code", "\0" * 512)
        assert not accepts(db, "Code", "\0" * 512 + "é")
        assert accepts(db, "Bytes", b"\0\xff")
        assert not accepts(db, "Bytes", b"\0\xff\0")


def test_extreme_length_facets_compare_against_sqlite_lengths_without_large_literals() -> None:
    limit = "9" * 5000
    bounded = recipe(f'<Property Name="Value" Type="Edm.String" MaxLength="{limit}"/>')
    fixed = recipe(
        f'<Property Name="Value" Type="Edm.Binary" MaxLength="{limit}" FixedLength="true"/>',
        legacy=True,
    )
    for ddl, value, accepted in ((bounded, "a\0b", True), (fixed, b"a\0b", False)):
        assert limit not in ddl
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(ddl)
            db.execute("INSERT INTO Item(Id) VALUES(1)")
            assert accepts(db, "Value", None)
            assert accepts(db, "Value", value) is accepted
