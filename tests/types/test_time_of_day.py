"""Verify clock-time identity, precision, and comparisons through generated SQLite recipes."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.edm import TimeOfDay
from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.temporal import register_temporal_operations

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Schedule" Alias="S">
    <TypeDefinition Name="Clock" UnderlyingType="Edm.TimeOfDay" Precision="12"/>
    <EntityType Name="Slot"><Key><PropertyRef Name="At"/></Key>
      <Property Name="At" Type="S.Clock" Nullable="false"/>
      <Property Name="Until" Type="S.Clock"/>
      <Property Name="Readings" Type="Collection(S.Clock)" Nullable="false"/>
      <NavigationProperty Name="Bookings" Type="Collection(S.Booking)" Partner="Slot">
        <OnDelete Action="SetDefault"/></NavigationProperty></EntityType>
    <EntityType Name="Booking"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="SlotTime" Type="S.Clock" DefaultValue="12:30:00.0000"/>
      <Property Name="EndTime" Type="S.Clock"/>
      <Property Name="Logged" Type="Edm.TimeOfDay"/>
      <NavigationProperty Name="Slot" Type="S.Slot" Partner="Bookings">
        <ReferentialConstraint Property="SlotTime" ReferencedProperty="At"/>
        <ReferentialConstraint Property="EndTime" ReferencedProperty="Until"/>
      </NavigationProperty></EntityType>
  </Schema></DataServices></Edmx>"""


def compile_xml(xml: str | bytes) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(compile_xml(METADATA)[0])
        yield connection


def test_cli_emits_canonical_time_keys_nonkey_constraints_and_reference_defaults(
    tmp_path: Path,
) -> None:
    source = tmp_path / "slots.xml"
    source.write_text(METADATA)
    out = tmp_path / "recipe"
    subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(out)], check=True
    )
    report = json.loads((out / "mapping.json").read_bytes())
    (rel,) = report["relationships"]
    assert rel["sql_columns"] == [["SlotTime", "At"]]
    assert rel["value_constraints"][0]["columns"] == ["EndTime", "Until"]
    assert "TimeOfDay.to_sql_key" in " ".join(
        report["entities"]["Schedule.Slot"]["properties"]["At"]["notes"]
    )
    now = TimeOfDay.to_sql_key("12:30")
    later = TimeOfDay.to_sql_key("12:30:00.000000000001")
    end = TimeOfDay.to_sql_key("23:59:59.500")
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((out / "schema.sql").read_text())
        connection.execute("INSERT INTO Slot(At,Until) VALUES (?,NULL),(?,?)", (now, later, end))
        for alternate in ("12:30", "12:30:00.00", TimeOfDay.to_sql_key("12:30:00.000")):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO Slot(At) VALUES (?)", (alternate,))
        connection.execute("INSERT INTO Booking(Id) VALUES (1)")
        connection.execute("INSERT INTO Booking(Id,SlotTime,EndTime) VALUES (2,?,?)", (later, end))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE Booking SET EndTime='23:59:59.500' WHERE Id=2")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE Slot SET Until=NULL WHERE At=?", (later,))
        connection.execute("INSERT INTO Slot__Readings VALUES (?,0,'12:30:00.00')", (later,))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE Slot__Readings SET owner__At='12:30'")
        connection.execute("DELETE FROM Slot WHERE At=?", (later,))
        assert (
            connection.execute("SELECT SlotTime,EndTime FROM Booking ORDER BY Id").fetchall()
            == [(now, None)] * 2
        )
        assert connection.execute("SELECT count(*) FROM Slot__Readings").fetchone() == (0,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "value",
    [
        "0:00",
        "00:0",
        "24:00",
        "23:59:60",
        "01:02:60.1",
        "01:60",
        "01:02:61",
        "01:02:",
        "01:02.1",
        "01:02:03.",
        "01:02:03.1234567890123",
        "01:02:03.1x",
        "01:02:03.+1",
        "０１:02",
        "01:02Z",
        "01:02:03+00:00",
        "01:02:03\0x",
        "01:02:03.1\0",
    ],
)
def test_invalid_clocks_fail_in_the_codec_and_stock_sqlite(
    db: sqlite3.Connection, value: str
) -> None:
    with pytest.raises(ValueError):
        TimeOfDay.to_sql(value)
    db.execute("INSERT INTO Slot(At) VALUES ('00:00:00')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO Slot__Readings VALUES ('00:00:00',0,?)", (value,))


def test_collation_compares_ordinary_spellings_to_the_picosecond(db: sqlite3.Connection) -> None:
    register_temporal_operations(db)
    db.execute("INSERT INTO Slot(At) VALUES ('00:00:00')")
    readings = [
        "23:59:59.999999999999",
        "12:30:00.000000000001",
        "12:30",
        "12:30:00.000",
        "23:59:59.9",
        "12:30:00",
        "00:00",
        "23:59:59.99",
    ]
    db.executemany("INSERT INTO Slot__Readings VALUES ('00:00:00',?,?)", enumerate(readings))
    db.execute("CREATE INDEX by_reading ON Slot__Readings(value COLLATE ODATA_TIMEOFDAY)")
    rows = db.execute(
        "SELECT value FROM Slot__Readings ORDER BY value COLLATE ODATA_TIMEOFDAY,ordinal"
    )
    assert [v for v, in rows] == [readings[i] for i in (6, 2, 3, 5, 1, 4, 7, 0)]
    assert db.execute(
        "SELECT count(*) FROM Slot__Readings WHERE value = ? COLLATE ODATA_TIMEOFDAY",
        ("12:30:00.0",),
    ).fetchone() == (3,)


@pytest.mark.parametrize(
    ("precision", "valid", "invalid"),
    [
        (None, "23:59:59", "23:59:59.0"),
        ("0", "00:00", "00:00:00.1"),
        ("+03", "12:00:01.100", "12:00:01.1000"),
        ("12", "01:02:03.999999999999", "01:02:03.9999999999999"),
    ],
)
def test_precision_applies_to_ordinary_property_writes(
    precision: str | None, valid: str, invalid: str
) -> None:
    attr = "" if precision is None else f' Precision="{precision}"'
    sql, _ = compile_xml(
        METADATA.replace(
            'Name="Logged" Type="Edm.TimeOfDay"', f'Name="Logged" Type="Edm.TimeOfDay"{attr}'
        )
    )
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(sql)
        connection.execute("INSERT INTO Booking(Id,SlotTime,Logged) VALUES (1,NULL,?)", (valid,))
        assert connection.execute("SELECT Logged FROM Booking").fetchone() == (valid,)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE Booking SET Logged=?", (invalid,))


@pytest.mark.parametrize("precision", ["-1", "13", "1.5", "variable", "１"])
def test_invalid_named_precision_fails_compilation(precision: str) -> None:
    with pytest.raises(ValueError, match="TimeOfDay Precision"):
        compile_xml(METADATA.replace('Precision="12"', f'Precision="{precision}"'))


def test_default_precision_is_checked_before_canonical_key_encoding() -> None:
    with pytest.raises(ValueError, match="SlotTime: Edm.TimeOfDay DefaultValue exceeds Precision"):
        compile_xml(METADATA.replace('Precision="12"', 'Precision="3"'))
