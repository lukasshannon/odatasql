"""Exercise date value semantics in the compiler, SQLite, and Python codec."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date

import pytest

from odatasql.edm import Date
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.temporal import register_temporal_operations

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Calendar">
    <TypeDefinition Name="Day" UnderlyingType="Edm.Date"/>
    <EntityType Name="Holiday"><Key><PropertyRef Name="Day"/></Key>
      <Property Name="Day" Type="Calendar.Day" Nullable="false"/>
      <Property Name="Observed" Type="Calendar.Day"/>
      <Property Name="Dates" Type="Collection(Calendar.Day)" Nullable="false"/>
    </EntityType>
    <EntityType Name="Event"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="HolidayDay" Type="Calendar.Day" DefaultValue="-0000-02-29"/>
      <Property Name="ObservedDay" Type="Calendar.Day"/>
      <Property Name="Recorded" Type="Edm.Date"/>
      <NavigationProperty Name="Holiday" Type="Calendar.Holiday">
        <ReferentialConstraint Property="HolidayDay" ReferencedProperty="Day"/>
        <ReferentialConstraint Property="ObservedDay" ReferencedProperty="Observed"/>
      </NavigationProperty>
    </EntityType>
  </Schema></DataServices></Edmx>"""


def recipe(xml: str | bytes = METADATA) -> str:
    model = Model(xml)
    return compile_model(model, model.relationships())[0]


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(recipe())
        yield connection


def test_date_keys_defaults_and_nullable_relationship_values(db: sqlite3.Connection) -> None:
    leap = Date.to_sql_key("-0000-02-29")
    assert leap == "0000-02-29"
    db.execute("INSERT INTO Holiday(Day) VALUES (?)", (leap,))
    db.execute("INSERT INTO Event(Id) VALUES (1)")
    assert db.execute("SELECT HolidayDay,ObservedDay FROM Event").fetchone() == (leap, None)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO Holiday(Day) VALUES ('-0000-02-29')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Event SET ObservedDay=?", (leap,))
    db.execute("INSERT INTO Holiday(Day,Observed) VALUES ('2000-01-01',?)", (leap,))
    db.execute("INSERT INTO Event(Id,HolidayDay,ObservedDay) VALUES (2,'2000-01-01',?)", (leap,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Holiday SET Observed=NULL WHERE Day='2000-01-01'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Event SET ObservedDay='-0000-02-29' WHERE Id=2")
    db.execute("INSERT INTO Holiday__Dates VALUES (?,0,'-0000-02-29')", (leap,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Holiday__Dates SET owner__Day='-0000-02-29'")
    assert db.execute("SELECT value FROM Holiday__Dates").fetchone() == ("-0000-02-29",)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "value",
    [
        "1900-02-29",
        "-0100-02-29",
        "2024-04-31",
        "2024-13-01",
        "2024-01-00",
        "--0001-01-01",
        "+2024-02-29",
        "02024-02-29",
        "-00000-02-29",
        "001-01-01",
        "2024-1-01",
        "2024-01-1",
        "garbage2024-01-01",
        "2024-01-01Z",
        "２０２４-01-01",
        "2024-01-01\0x",
        "2024-01-01\n",
    ],
)
def test_invalid_date_fails_codec_and_direct_sqlite_writes(
    db: sqlite3.Connection, value: str
) -> None:
    with pytest.raises(ValueError):
        Date.to_sql(value)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO Event(Id,HolidayDay,Recorded) VALUES (1,NULL,?)", (value,))


def test_all_month_ends_over_a_gregorian_cycle(db: sqlite3.Connection) -> None:
    for year in range(1800, 2200):
        for month in range(1, 13):
            for day in range(28, 32):
                value = f"{year}-{month:02}-{day:02}"
                try:
                    expected = date(year, month, day).isoformat()
                except ValueError:
                    expected = None
                row_id = year * 10000 + month * 100 + day
                changed = db.execute(
                    "INSERT OR IGNORE INTO Event(Id,HolidayDay,Recorded) VALUES (?,NULL,?)",
                    (row_id, value),
                ).rowcount
                assert changed == (expected is not None), value


def test_date_collation_orders_extended_years_and_compares_year_zero(
    db: sqlite3.Connection,
) -> None:
    long_year = "1" + "0" * 4500
    ordered = [
        f"-{long_year}-02-29",
        "-10000-12-31",
        "-0001-01-01",
        "-0001-12-31",
        "-0000-02-29",
        "0000-02-29",
        "0001-01-01",
        "9999-12-31",
        "10000-01-01",
        f"{long_year}-02-29",
    ]
    for i, value in enumerate(reversed(ordered), 1):
        db.execute(
            "INSERT INTO Event(Id,HolidayDay,Recorded) VALUES (?,NULL,?)", (i, Date.to_sql(value))
        )
    register_temporal_operations(db)
    db.execute("CREATE INDEX event_recorded ON Event(Recorded COLLATE ODATA_DATE)")
    dates = db.execute("SELECT Recorded FROM Event ORDER BY Recorded COLLATE ODATA_DATE, Id DESC")
    assert [day for day, in dates] == ordered
    assert db.execute(
        "SELECT count(*) FROM Event WHERE Recorded=? COLLATE ODATA_DATE", ("0000-02-29",)
    ).fetchone() == (2,)


def test_date_rejects_inapplicable_named_precision_and_impossible_default() -> None:
    with pytest.raises(ValueError, match="Precision is not applicable to Edm.Date"):
        recipe(
            METADATA.replace('UnderlyingType="Edm.Date"', 'UnderlyingType="Edm.Date" Precision="3"')
        )
    with pytest.raises(ValueError, match="Invalid calendar date"):
        recipe(METADATA.replace('DefaultValue="-0000-02-29"', 'DefaultValue="1900-02-29"'))


def local_timestamp_schema(facets: str) -> str:
    """Compile a legacy local timestamp with the supplied property facets."""
    return recipe(f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">
        <DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2007/05/edm" Namespace="Calendar">
        <EntityType Name="Event"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Recorded" Type="Edm.DateTime" {facets}/>
        </EntityType></Schema></DataServices></Edmx>""")


def test_legacy_local_timestamp_validates_direct_writes_and_defaults() -> None:
    sql = local_timestamp_schema('Precision="3" DefaultValue="2000-02-29T23:59:59.123"')
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(sql)
        connection.execute("INSERT INTO Event (Id) VALUES (1)")
        assert connection.execute("SELECT Recorded FROM Event").fetchone() == (
            "2000-02-29T23:59:59.123",
        )
        update = "UPDATE Event SET Recorded=?"
        for value in (None, "2000-02-29T00:00", "2026-04-30T23:59:59.0"):
            connection.execute(update, (value,))
        for invalid in (
            "1900-02-29T12:30",
            "2026-04-31T10:20",
            "2026-01-01T29:00",
            "2026-01-01T12:30:60",
            "2026-01-01T12:30:00.1234",
            "2026-01-01T12:30Z",
            "2026-01-01T12:30garbage",
            "2026-01-01T12:30\x00",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(update, (invalid,))
    with pytest.raises(ValueError, match="DefaultValue exceeds Precision"):
        local_timestamp_schema('Precision="2" DefaultValue="2000-02-29T00:00:00.123"')


def test_legacy_unspecified_timestamp_precision_preserves_codec_range() -> None:
    sql = local_timestamp_schema("")
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(sql)
        value = "2026-01-01T00:00:00.123456789012"
        connection.execute("INSERT INTO Event VALUES (1,?)", (value,))
        assert connection.execute("SELECT Recorded FROM Event").fetchone() == (value,)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE Event SET Recorded=?", (value + "3",))
