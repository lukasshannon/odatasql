"""Query enum labels, aliases and flag masks using only the generated SQL."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def schema(types: str) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Docs">{types}
        <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Access" Type="Docs.Access"/></EntityType></Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())


ACCESS = """<EnumType Name="Access" UnderlyingType="Edm.Int64" IsFlags="true">
    <Member Name="None" Value="0"/><Member Name="Read" Value="1"/><Member Name="Voir" Value="1"/>
    <Member Name="Write" Value="2"/><Member Name="ReadWrite" Value="3"/>
    <Member Name="Archive" Value="4611686018427387904"/></EnumType>"""


def test_lookup_labels_keep_all_aliases_and_left_join_preserves_unrecognized_values() -> None:
    sql, mapping = schema(ACCESS)
    view = mapping["enumerations"]["Docs.Access"]["view"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        rows = db.execute(
            f'SELECT ordinal,name,value,is_canonical FROM "{view}" ORDER BY ordinal'
        ).fetchall()
        assert rows == [
            (0, "None", 0, 1),
            (1, "Read", 1, 1),
            (2, "Voir", 1, 0),
            (3, "Write", 2, 1),
            (4, "ReadWrite", 3, 1),
            (5, "Archive", 1 << 62, 1),
        ]
        db.executemany(
            "INSERT INTO Entry VALUES (?,?)", enumerate([0, 1, 3, (1 << 62) | 2, 8, None])
        )
        labels = f'SELECT Id,name FROM Entry LEFT JOIN "{view}" ON Access=value AND is_canonical ORDER BY Id'
        assert db.execute(labels).fetchall() == [
            (0, "None"),
            (1, "Read"),
            (2, "ReadWrite"),
            (3, None),
            (4, None),
            (5, None),
        ]
        has = f'SELECT (Access & value) = value FROM Entry JOIN "{view}" ON name=? ORDER BY Id'
        assert db.execute(has, ("ReadWrite",)).fetchall() == [(0,), (0,), (1,), (0,), (0,), (None,)]
        assert db.execute(has, ("Archive",)).fetchall() == [(0,), (0,), (0,), (1,), (0,), (None,)]
        assert db.execute(has, ("None",)).fetchall() == [(1,), (1,), (1,), (1,), (1,), (None,)]
        with pytest.raises(sqlite3.OperationalError):
            db.execute(f'DELETE FROM "{view}"')


def test_large_and_case_colliding_enum_declarations_remain_separately_addressable() -> None:
    members = "".join(f'<Member Name="Code{i}"/>' for i in range(720))
    sql, report = schema(ACCESS + f'<EnumType Name="access">{members}</EnumType>')
    upper, lower = [report["enumerations"][name]["view"] for name in ("Docs.Access", "Docs.access")]
    assert upper.lower() != lower.lower()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute(f'SELECT count(*), max(value) FROM "{lower}"').fetchone() == (720, 719)
        assert db.execute(f'SELECT count(*) FROM "{upper}"').fetchone() == (6,)


@pytest.mark.parametrize(("flag", "expected"), [(" 1 ", True), ("0", False)])
def test_legacy_flag_spelling_and_empty_enum_view(flag: str, expected: bool) -> None:
    model = Model(
        f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0"><DataServices>
        <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Old"><EnumType Name="Code" IsFlags="{flag}"/>
        <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Code" Type="Old.Code"/></EntityType></Schema></DataServices></Edmx>"""
    )
    sql, report = compile_model(model, model.relationships())
    info = report["enumerations"]["Old.Code"]
    assert info["is_flags"] is expected
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert (
            db.execute(f'SELECT ordinal,name,value,is_canonical FROM "{info["view"]}"').fetchall()
            == []
        )
        db.execute("INSERT INTO Entry VALUES (1,42)")


def test_signed_extremes_are_stored_as_exact_integers_in_the_lookup() -> None:
    sql, report = schema(ACCESS + """<EnumType Name="Number" UnderlyingType="Edm.Int64">
        <Member Name="Low" Value="-9223372036854775808"/><Member Name="High" Value="9223372036854775807"/>
        </EnumType>""")
    view = report["enumerations"]["Docs.Number"]["view"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute(
            f'SELECT value,typeof(value) FROM "{view}" ORDER BY ordinal'
        ).fetchall() == [(-(1 << 63), "integer"), ((1 << 63) - 1, "integer")]
