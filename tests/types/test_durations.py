"""Verify elapsed durations in generated SQLite keys, collections, and ordinary columns."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import localcontext
from itertools import product

import pytest

from odatasql.edm import Duration, Time
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.temporal import register_temporal_operations

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Schedule">
    <TypeDefinition Name="Interval" UnderlyingType="Edm.Duration" Precision="12"/>
    <EntityType Name="Period"><Key><PropertyRef Name="Span"/></Key>
      <Property Name="Span" Type="Schedule.Interval" Nullable="false"/>
      <Property Name="Samples" Type="Collection(Schedule.Interval)" Nullable="false"/>
    </EntityType>
    <EntityType Name="Event"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="PeriodSpan" Type="Schedule.Interval" DefaultValue="P1D"/>
      <Property Name="Delay" Type="Edm.Duration"/>
      <NavigationProperty Name="Period" Type="Schedule.Period">
        <ReferentialConstraint Property="PeriodSpan" ReferencedProperty="Span"/>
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


def test_keys_references_defaults_and_collection_elements(db: sqlite3.Connection) -> None:
    day = Duration.to_sql_key("P1D")
    assert day == Duration.to_sql_key("+PT24H") == Duration.to_sql_key("PT1440M") == "PT86400S"
    assert Duration.to_sql_key("-P0DT0H00M00.0000S") == "PT0S"
    db.execute("INSERT INTO Period VALUES (?)", (day,))
    db.execute("INSERT INTO Event(Id) VALUES (1)")
    assert db.execute("SELECT PeriodSpan FROM Event").fetchone() == (day,)
    for alternate in ("P1D", "+PT86400S", "pt86400s", "PT86400.0S", "PT086400S", "-PT0S"):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Period VALUES (?)", (alternate,))
    db.execute("INSERT INTO Period__Samples VALUES (?,0,'P01Dt000H')", (day,))
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Event SET PeriodSpan='PT24H'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Period__Samples SET owner__Span='PT1440M'")
    assert db.execute("SELECT value FROM Period__Samples").fetchone() == ("P01Dt000H",)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "value",
    [
        "P",
        "PT",
        "P1DT",
        "P1Y",
        "P2M",
        "P1DT.2S",
        "PT1.S",
        "PT1.0M",
        "PT1M1H",
        "PT1S1S",
        "P1T2H",
        "P1D1T2S",
        "PT0H1",
        "3PT1S",
        "PT１S",
        "--PT1S",
        "P-1D",
        "PT1e9S",
        "PT1.1234567890123S",
        "PT1S\0x",
        "P2D\n",
    ],
)
def test_invalid_interval_rejected_on_direct_writes_and_by_codec(
    db: sqlite3.Connection, value: str
) -> None:
    db.execute("INSERT INTO Period VALUES ('PT0S')")
    with pytest.raises(ValueError):
        Duration.to_sql(value)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO Period__Samples VALUES ('PT0S',0,?)", (value,))


def test_all_component_combinations_store_and_compare_by_elapsed_time(
    db: sqlite3.Connection,
) -> None:
    db.execute("INSERT INTO Period VALUES ('PT0S')")
    for index, (days, hours, minutes, seconds) in enumerate(
        product((0, 2), (0, 80), (0, 75), (0, 130))
    ):
        if not any((days, hours, minutes, seconds)):
            continue
        clock = "".join(
            f"{n}{unit}" for n, unit in ((hours, "H"), (minutes, "M"), (seconds, "S")) if n
        )
        value = "-P" + ("2D" if days else "") + ("T" + clock if clock else "")
        db.execute("INSERT INTO Period__Samples VALUES ('PT0S',?,?)", (index, value))
        assert Duration.total_seconds(value) == -(
            days * 86400 + hours * 3600 + minutes * 60 + seconds
        )


def test_elapsed_time_collation_is_exact_beyond_machine_and_decimal_context_limits(
    db: sqlite3.Connection,
) -> None:
    huge = "1" + "0" * 4500
    values = [
        f"-P{huge}D",
        "-PT0.000000000001S",
        "-P0D",
        "PT0S",
        "+P1D",
        "PT1440M",
        "PT24H0.000000000001S",
        f"P{huge}DT0.000000000001S",
    ]
    db.execute("INSERT INTO Period VALUES ('PT0S')")
    db.executemany("INSERT INTO Period__Samples VALUES ('PT0S',?,?)", enumerate(reversed(values)))
    with localcontext() as ctx:
        ctx.prec = 2
        register_temporal_operations(db)
        db.execute("CREATE INDEX by_duration ON Period__Samples(value COLLATE ODATA_DURATION)")
        result = db.execute(
            "SELECT value FROM Period__Samples ORDER BY value COLLATE ODATA_DURATION, ordinal DESC"
        )
        assert [value for value, in result] == values
        assert db.execute(
            "SELECT count(*) FROM Period__Samples WHERE value=? COLLATE ODATA_DURATION",
            ("PT86400S",),
        ).fetchone() == (2,)
        assert Duration.to_sql_key(values[-1]) == "PT864" + "0" * 4502 + ".000000000001S"


def test_omitted_precision_and_declared_precision(db: sqlite3.Connection) -> None:
    db.execute("INSERT INTO Event(Id,PeriodSpan,Delay) VALUES (1,NULL,'PT1S')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE Event SET Delay='PT1.0S'")
    sql = recipe(
        METADATA.replace(
            'Name="Delay" Type="Edm.Duration"', 'Name="Delay" Type="Edm.Duration" Precision="2"'
        )
    )
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(sql)
        conn.execute("INSERT INTO Event(Id,PeriodSpan,Delay) VALUES (1,NULL,'PT01.20S')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE Event SET Delay='PT1.200S'")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('Precision="12"', 'Precision="13"', "Edm.Duration Precision"),
        ('Precision="12"', 'Precision="-1"', "Edm.Duration Precision"),
        ('DefaultValue="P1D"', 'DefaultValue="P1DT"', "Invalid Duration"),
        ('DefaultValue="P1D"', 'DefaultValue="PT1.0000000000000S"', "Invalid Duration"),
    ],
)
def test_invalid_facets_and_defaults_fail_during_compilation(
    old: str, new: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        recipe(METADATA.replace(old, new))


def test_default_precision_applies_before_key_normalization() -> None:
    xml = METADATA.replace('Precision="12"', 'Precision="2"').replace(
        'DefaultValue="P1D"', 'DefaultValue="PT1.000S"'
    )
    with pytest.raises(ValueError, match="PeriodSpan: Edm.Duration DefaultValue exceeds Precision"):
        recipe(xml)


def legacy_time_recipe(facets: str = "") -> str:
    """Generate a schema for one legacy time property."""
    return recipe(f"""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
      <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="D">
        <EntityType Name="Sample"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Clock" Type="Edm.Time" {facets}/>
        </EntityType></Schema></DataServices></Edmx>""")


def test_legacy_time_direct_writes_match_the_duration_form_codec() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(legacy_time_recipe())
        db.execute("INSERT INTO Sample VALUES (1,NULL)")
        for value in ("PT0S", "P1D", "-P2DT3H4M5.0100S", "PT0.0000000000001S"):
            db.execute("UPDATE Sample SET Clock=?", (value,))
            assert Time.from_sql(db.execute("SELECT Clock FROM Sample").fetchone()[0]) == value
        for value in (
            "PT",
            "P",
            "+PT1S",
            "pt1s",
            "PT1S2H",
            "PT.S",
            "PT1H.S",
            "PT1SS",
            "P1DT",
            "PT1S\0",
        ):
            with pytest.raises(ValueError):
                Time.to_sql(value)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Sample SET Clock=?", (value,))


@pytest.mark.parametrize(
    ("precision", "value", "overflow"),
    [
        ("-0", "PT1S", "PT1.0S"),
        ("0", "PT1.S", "PT.1S"),
        ("2", "-PT1M.50S", "PT1M.500S"),
        ("+003", "PT1.001S", "PT1.0001S"),
        ("13", "PT1.0000000000001S", "PT1.00000000000001S"),
    ],
)
def test_legacy_time_precision_on_defaults_and_writes(
    precision: str, value: str, overflow: str
) -> None:
    facet = f'Precision="{precision}"'
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(legacy_time_recipe(f'{facet} DefaultValue="{value}"'))
        db.execute("INSERT INTO Sample(Id) VALUES (1)")
        assert db.execute("SELECT Clock FROM Sample").fetchone() == (value,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Sample SET Clock=?", (overflow,))
    with pytest.raises(ValueError, match="DefaultValue exceeds Precision"):
        legacy_time_recipe(f'{facet} DefaultValue="{overflow}"')


def test_legacy_time_precision_validates_unbounded_xml_integer() -> None:
    with pytest.raises(ValueError, match="Invalid Precision"):
        legacy_time_recipe('Precision="-1"')
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(legacy_time_recipe('Precision="' + "9" * 5000 + '"'))
        db.execute("INSERT INTO Sample VALUES(1,?)", ("PT0." + "1" * 100 + "S",))


def test_legacy_time_key_and_reference_share_elapsed_seconds() -> None:
    model = Model("""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
      <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="D">
      <EntityType Name="Slot"><Key><PropertyRef Name="Start"/></Key>
        <Property Name="Start" Type="Edm.Time" Nullable="false" DefaultValue="PT1M"/></EntityType>
      <EntityType Name="Booking"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Start" Type="Edm.Time" DefaultValue="PT60.0S"/>
        <Property Name="Original" Type="Edm.Time" DefaultValue="PT60.0S"/></EntityType>
      <Association Name="Bookings"><End Role="Slot" Type="D.Slot" Multiplicity="1"/>
        <End Role="Booking" Type="D.Booking" Multiplicity="*"/>
        <ReferentialConstraint><Principal Role="Slot"><PropertyRef Name="Start"/></Principal>
        <Dependent Role="Booking"><PropertyRef Name="Start"/></Dependent></ReferentialConstraint>
      </Association></Schema></DataServices></Edmx>""")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(compile_model(model, model.relationships())[0])
        db.execute("INSERT INTO Slot DEFAULT VALUES")
        db.execute("INSERT INTO Booking(Id) VALUES(1)")
        assert db.execute("SELECT Start, Original FROM Booking").fetchone() == ("PT60S", "PT60.0S")
        for spelling in ("PT1M", "PT60.S", "PT060S", "PT60.0S"):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute("INSERT INTO Slot VALUES(?)", (spelling,))
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("INSERT INTO Slot VALUES(?)", (Time.to_sql_key(spelling),))
        later = Time.to_sql_key("PT1M.0000000000001S")
        assert later == "PT60.0000000000001S"
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("UPDATE Booking SET Start=?", (later,))
        db.execute("INSERT INTO Slot VALUES(?)", (later,))
        db.execute("UPDATE Booking SET Start=?", (later,))


def test_legacy_time_index_compares_elapsed_seconds_exactly() -> None:
    values = ("-PT.1S", "PT.5S", "PT.50000000000001S", "PT1M", "PT60.S", "PT100S")
    with closing(sqlite3.connect(":memory:")) as db, localcontext() as context:
        context.prec = 2
        db.executescript(legacy_time_recipe())
        register_temporal_operations(db)
        db.executemany("INSERT INTO Sample VALUES(?,?)", reversed(list(enumerate(values))))
        db.execute("CREATE INDEX by_clock ON Sample(Clock COLLATE ODATA_TIME)")
        rows = db.execute("SELECT Clock FROM Sample ORDER BY Clock COLLATE ODATA_TIME, Id")
        assert [value for (value,) in rows] == list(values)
        query = "SELECT Id FROM Sample WHERE Clock = ? COLLATE ODATA_TIME ORDER BY Id"
        assert db.execute(query, ("PT60.0S",)).fetchall() == [(3,), (4,)]
        assert any(
            "by_clock" in row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query, ("PT60S",))
        )
