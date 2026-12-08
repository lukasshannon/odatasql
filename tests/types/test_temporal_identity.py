"""Check exact instants through SQLite sorting, primary keys, and foreign keys."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing

import pytest

from odatasql.edm import DateTime, DateTimeOffset
from odatasql.sqlite import SQLiteValue, apply_insert_defaults
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.temporal import register_temporal_operations


@pytest.mark.parametrize(
    ("local", "utc"),
    [
        ("2024-03-01T00:00:00.000000000001+00:01", "2024-02-29T23:59:00.000000000001Z"),
        ("1900-03-01T00:00:00+14:00", "1900-02-28T10:00:00Z"),
        ("0000-01-01T00:10+00:30", "-0001-12-31T23:40:00Z"),
        ("-0001-12-31T23:50-00:30", "0000-01-01T00:20:00Z"),
        ("9999-12-31T23:59:59.1000-14:00", "10000-01-01T13:59:59.1Z"),
        ("-0400-03-01T00:00+14:00", "-0400-02-29T10:00:00Z"),
    ],
)
def test_key_codec_preserves_instants_across_calendar_boundaries(local: str, utc: str) -> None:
    assert DateTimeOffset.to_sql_key(local) == utc
    assert DateTimeOffset.instant(local) == DateTimeOffset.instant(utc)
    assert DateTimeOffset.to_sql(local) == local


def test_comparison_preserves_offsets_and_orders_picoseconds() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        register_temporal_operations(db)
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, stamp TEXT)")
        values = [
            "2023-12-31T23:59:59.999999999999Z",
            "2024-01-01T01:00:00.000000000001+01:00",
            "2023-12-31T17:00:00-07:00",
            "2024-01-01T00:00Z",
            "-0002-01-01T00:00Z",
            "-0010-01-01T00:00Z",
            "10000-01-01T00:00Z",
            None,
        ]
        db.executemany("INSERT INTO events VALUES (?,?)", enumerate(values))
        rows = db.execute(
            "SELECT id,stamp FROM events ORDER BY stamp COLLATE ODATA_DATETIMEOFFSET,id"
        )
        assert list(rows) == [(i, values[i]) for i in (7, 5, 4, 0, 2, 3, 1, 6)]
        assert db.execute(
            "SELECT count(*) FROM events WHERE stamp = ? COLLATE ODATA_DATETIMEOFFSET",
            ("2024-01-01T00:00:00Z",),
        ).fetchone() == (2,)


def test_generated_schema_enforces_utc_keys_and_normalizes_reference_defaults() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Log">
          <TypeDefinition Name="Stamp" UnderlyingType="Edm.DateTimeOffset" Precision="12"/>
          <EntityType Name="Event"><Key><PropertyRef Name="At"/></Key>
            <Property Name="At" Type="Log.Stamp" Nullable="false"/>
          </EntityType>
          <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <Property Name="EventAt" Type="Log.Stamp" DefaultValue="2024-03-01T00:00+01:00"/>
            <NavigationProperty Name="Event" Type="Log.Event">
              <ReferentialConstraint Property="EventAt" ReferencedProperty="At"/>
            </NavigationProperty>
          </EntityType>
        </Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    assert "DateTimeOffset.to_sql_key" in " ".join(
        report["entities"]["Log.Entry"]["properties"]["EventAt"]["notes"]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        instant = "2024-02-29T23:00:00Z"
        db.execute("INSERT INTO Event VALUES (?)", (instant,))
        db.execute("INSERT INTO Entry(Id) VALUES (1)")
        assert db.execute("SELECT EventAt FROM Entry").fetchone() == (instant,)
        for bad in [
            "2024-03-01T00:00:00+01:00",
            "2024-02-29T23:00:00.000Z",
            "02024-02-29T23:00:00Z",
            "2024-02-29T23:00Z",
            "2024-02-29t23:00:00z",
            "2024-02-29T23:00:00z",
            "-0000-01-01T00:00:00Z",
            "1900-02-29T00:00:00Z",
            "2024-99-31T00:00:00Z",
            "2024-11-31T00:00:00Z",
            "2024-02-29T00:00:00.1xZ",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Event VALUES (?)", (bad,))
        later = "2024-02-29T23:00:00.000000000001Z"
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Entry SET EventAt=?", (later,))
        db.execute("INSERT INTO Event VALUES (?)", (later,))
        db.execute("UPDATE Entry SET EventAt=?", (later,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_indexed_legacy_timestamps_compare_local_dates_then_exact_times() -> None:
    """Queries on ordinary local timestamps preserve spellings and compare their values."""
    values = [
        "10000-01-01T00:00",
        "-0001-12-31T23:59:59.999999999999",
        "0000-02-29T12:00:00.000000000001",
        "-0000-02-29T12:00",
        "0000-02-29T12:00:00.000",
        "9999-12-31T23:59",
        "-0010-01-01T00:00",
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        register_temporal_operations(db)
        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, stamp TEXT)")
        db.executemany("INSERT INTO events VALUES (?,?)", enumerate(values))
        db.execute("CREATE INDEX by_stamp ON events(stamp COLLATE ODATA_DATETIME)")
        rows = db.execute("SELECT stamp FROM events ORDER BY stamp COLLATE ODATA_DATETIME,id")
        assert [value for (value,) in rows] == [values[i] for i in (6, 1, 3, 4, 2, 5, 0)]
        matches = db.execute(
            "SELECT id FROM events WHERE stamp = ? COLLATE ODATA_DATETIME ORDER BY id",
            ("0000-02-29T12:00:00",),
        )
        assert matches.fetchall() == [(3,), (4,)]


def test_legacy_timestamp_identity_across_association_and_defaults() -> None:
    """A local timestamp and its references use one exact spelling in SQLite."""
    model = Model("""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx">
        <DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Log">
          <EntityType Name="Meeting"><Key><PropertyRef Name="Start"/></Key>
            <Property Name="Start" Type="Edm.DateTime" Nullable="false" DefaultValue="-0000-02-29T12:00"/>
          </EntityType>
          <EntityType Name="Booking"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <Property Name="Starts" Type="Edm.DateTime" DefaultValue="0000-02-29T12:00:00.000"/>
            <Property Name="Original" Type="Edm.DateTime" DefaultValue="0000-02-29T12:00:00.000"/>
          </EntityType>
          <Association Name="Bookings">
            <End Role="Meeting" Type="Log.Meeting" Multiplicity="1"/>
            <End Role="Booking" Type="Log.Booking" Multiplicity="*"/>
            <ReferentialConstraint>
              <Principal Role="Meeting"><PropertyRef Name="Start"/></Principal>
              <Dependent Role="Booking"><PropertyRef Name="Starts"/></Dependent>
            </ReferentialConstraint>
          </Association>
        </Schema></DataServices></Edmx>""")
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Meeting DEFAULT VALUES")
        db.execute("INSERT INTO Booking(Id) VALUES (1)")
        assert db.execute("SELECT Starts, Original FROM Booking").fetchone() == (
            "0000-02-29T12:00:00",
            "0000-02-29T12:00:00.000",
        )
        for spelling in ("-0000-02-29T12:00:00", "0000-02-29T12:00", "0000-02-29T12:00:00.0"):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute("INSERT INTO Meeting VALUES (?)", (spelling,))
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("INSERT INTO Meeting VALUES (?)", (DateTime.to_sql_key(spelling),))
        later = DateTime.to_sql_key("0000-02-29T12:00:00.000000000001")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("UPDATE Booking SET Starts=?", (later,))
        db.execute("INSERT INTO Meeting VALUES (?)", (later,))
        db.execute("UPDATE Booking SET Starts=?", (later,))


def stamp_recipe(property_xml: str, *, legacy: bool = False) -> str:
    """Compile timestamp properties in the requested metadata namespace."""
    schema = (
        "http://schemas.microsoft.com/ado/2009/11/edm"
        if legacy
        else "http://docs.oasis-open.org/odata/ns/edm"
    )
    edmx = (
        "http://schemas.microsoft.com/ado/2007/06/edmx"
        if legacy
        else "http://docs.oasis-open.org/odata/ns/edmx"
    )
    model = Model(f"""<Edmx xmlns="{edmx}"><DataServices>
      <Schema xmlns="{schema}" Namespace="Log"><EntityType Name="Record"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{property_xml}
      </EntityType></Schema></DataServices></Edmx>""")
    return compile_model(model, model.relationships())[0]


@pytest.fixture
def timestamps() -> Iterator[sqlite3.Connection]:
    """Yield a database with a collection of picosecond timestamps."""
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(
            stamp_recipe(
                '<Property Name="At" Type="Collection(Edm.DateTimeOffset)" Precision="12"/>'
            )
        )
        db.execute("INSERT INTO Record VALUES (1)")
        yield db


@pytest.mark.parametrize(
    "value",
    [
        "1900-02-29T23:45Z",
        "2024-02-30T12:00Z",
        "00000-01-01T00:00Z",
        "2024-01-01T24:00Z",
        "2024-01-01T12:60Z",
        "2024-01-01T23:59:60Z",
        "2024-01-01T00:00:00.Z",
        "2024-01-01T00:00:00.1234567890123Z",
        "2024-01-01T00:00:00.1x+00:00",
        "2024-01-01T00:00",
        "2024-01-01T00:00+14:01",
        "2024-01-01T00:00-00:60",
        "2024-01-01T00:00Z+00:00",
        "2024-01-01T00:00Z\0x",
        "2024-01-01T00:00+０２:00",
    ],
)
def test_invalid_ordinary_timestamp_rejected_by_codec_and_sqlite(
    timestamps: sqlite3.Connection, value: str
) -> None:
    with pytest.raises(ValueError):
        DateTimeOffset.to_sql(value)
    with pytest.raises(sqlite3.IntegrityError):
        timestamps.execute("INSERT INTO Record__At VALUES (1,0,?)", (value,))


def test_ordinary_timestamp_preserves_spelling_and_orders_extended_years(
    timestamps: sqlite3.Connection,
) -> None:
    year = "1" + "0" * 4500
    before = "9" * 4500 + "-12-31T23:59:00Z"
    local = year + "-01-01t00:00+00:01"
    assert DateTimeOffset.to_sql_key(local) == before
    values = ["-0400-02-29t00:00z", "2000-02-29T23:59:59.999999999999-14:00", local, before]
    for i, value in enumerate(values):
        timestamps.execute(
            "INSERT INTO Record__At VALUES (1,?,?)", (i, DateTimeOffset.to_sql(value))
        )
    register_temporal_operations(timestamps)
    assert timestamps.execute(
        "SELECT value FROM Record__At ORDER BY value COLLATE ODATA_DATETIMEOFFSET,ordinal"
    ).fetchall() == [(v,) for v in values]
    assert timestamps.execute(
        "SELECT count(*) FROM Record__At WHERE value=? COLLATE ODATA_DATETIMEOFFSET", (before,)
    ).fetchone() == (2,)


@pytest.mark.parametrize(
    ("facet", "valid", "invalid"),
    [
        ("", "2024-01-01T23:59Z", "2024-01-01T23:59:00.0Z"),
        (' Precision="3"', "2024-01-01T23:59:10.120+01:30", "2024-01-01T23:59:10.1200+01:30"),
    ],
)
def test_timestamp_precision_on_writes_and_defaults(facet: str, valid: str, invalid: str) -> None:
    prop = f'<Property Name="At" Type="Edm.DateTimeOffset"{facet} DefaultValue="{valid}"/>'
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stamp_recipe(prop))
        db.execute("INSERT INTO Record(Id) VALUES (1)")
        assert db.execute("SELECT At FROM Record").fetchone() == (valid,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Record SET At=?", (invalid,))
        db.execute("UPDATE Record SET At=NULL")
    with pytest.raises(ValueError, match="At: Edm.DateTimeOffset DefaultValue exceeds Precision"):
        stamp_recipe(prop.replace(valid, invalid))


def test_utc_annotation_and_legacy_fractional_timestamp() -> None:
    prop = (
        '<Property Name="At" Type="Edm.DateTimeOffset"><Annotation Term="Semantics.TimeZone" String="UTC"/>'
        "</Property>"
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stamp_recipe(prop))
        for i, zone in enumerate(("Z", "z", "+00:00", "-00:00")):
            db.execute("INSERT INTO Record VALUES (?,?)", (i, "2000-01-01T00:00" + zone))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Record SET At='2000-01-01T00:00-00:01'")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stamp_recipe(prop, legacy=True))
        db.execute("INSERT INTO Record VALUES (1,'2024-02-29T12:00:00.1234567Z')")


@pytest.mark.parametrize("child_notation", [False, True])
@pytest.mark.parametrize(
    ("edm_type", "facets", "term", "kind", "constant", "value"),
    [
        ("Edm.DateTimeOffset", "", "TimeZone", "String", "UTC", "2000-01-01T01:00+01:00"),
        ("Edm.String", 'MaxLength="3"', "FixedLength", "Bool", "true", "a"),
        ("Edm.Binary", 'MaxLength="3"', "FixedLength", "Bool", "true", b"a"),
    ],
)
def test_qualified_semantics_does_not_restrict_every_row(
    edm_type: str,
    facets: str,
    term: str,
    kind: str,
    constant: str,
    value: str | bytes,
    child_notation: bool,
) -> None:
    end = (
        f"><{kind}>{constant}</{kind}></Annotation>"
        if child_notation
        else f' {kind}="{constant}"/>'
    )
    prop = (
        f'<Property Name="At" Type="{edm_type}" {facets}>'
        f'<Annotation Term="Semantics.{term}" Qualifier="Export"{end}</Property>'
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stamp_recipe(prop))
        db.execute("INSERT INTO Record VALUES (1,?)", (value,))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(stamp_recipe(prop.replace(' Qualifier="Export"', "")))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Record VALUES (1,?)", (value,))


def test_invalid_precision_fails_before_recipe_publication() -> None:
    with pytest.raises(ValueError, match="Edm.DateTimeOffset Precision"):
        stamp_recipe('<Property Name="At" Type="Edm.DateTimeOffset" Precision="13"/>')


@pytest.mark.parametrize("version", ["4.0", "4.01"])
@pytest.mark.parametrize("plus", ["%2B", "%2b"])
def test_encoded_sign_in_temporal_defaults(version: str, plus: str) -> None:
    """Apply the declaring literal grammar before choosing key or ordinary storage."""
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Log">
        <TypeDefinition Name="Stamp" UnderlyingType="Edm.DateTimeOffset"/>
        <EntityType Name="Event"><Key><PropertyRef Name="At"/><PropertyRef Name="Span"/></Key>
          <Property Name="At" Type="Log.Stamp" Nullable="false" DefaultValue="2024-03-01T00:00{plus}01:00"/>
          <Property Name="Span" Type="Edm.Duration" Nullable="false" DefaultValue="{plus}PT1M"/>
          <Property Name="ObservedAt" Type="Log.Stamp" DefaultValue="2024-03-01T00:00{plus}01:00"/>
          <Property Name="Elapsed" Type="Edm.Duration" DefaultValue="{plus}PT1M"/>
          <Property Name="Label" Type="Edm.String" DefaultValue="{plus}"/>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Event DEFAULT VALUES")
        assert db.execute("SELECT At, Span, ObservedAt, Elapsed, Label FROM Event").fetchone() == (
            "2024-02-29T23:00:00Z",
            "PT60S",
            "2024-03-01T00:00+01:00",
            "+PT1M",
            plus,
        )


@pytest.mark.parametrize(
    "value",
    [
        "2024-03-01T00%3A00%2B01:00",
        "2024-03-01T00:00%2D01:00",
        "2024-03-01T00:00%252B01:00",
    ],
)
def test_temporal_default_rejects_other_percent_escapes(value: str) -> None:
    """Only the positive sign has a percent-encoded spelling in these metadata literals."""
    with pytest.raises(ValueError):
        stamp_recipe(f'<Property Name="At" Type="Edm.DateTimeOffset" DefaultValue="{value}"/>')


def test_encoded_timestamp_default_respects_precision() -> None:
    """Check fractional precision after reading the offset sign."""
    with pytest.raises(ValueError, match="At: Edm.DateTimeOffset DefaultValue exceeds Precision"):
        stamp_recipe(
            '<Property Name="At" Type="Edm.DateTimeOffset" DefaultValue="2024-03-01T00:00:00.0%2B01:00"/>'
        )


def test_nested_temporal_default_depends_on_presence_and_omission() -> None:
    """A missing member receives its default only within a present complex value."""
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Log">
        <ComplexType Name="Interval">
          <Property Name="Span" Type="Edm.Duration" DefaultValue="%2BPT1M"/>
        </ComplexType>
        <EntityType Name="Event"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Timing" Type="Log.Interval"/>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    sql, mapping = compile_model(model, model.relationships())
    presence = mapping["conditional_defaults"]["Event"]["Timing__Span"]["presence_column"]
    rows: list[dict[str, SQLiteValue]] = [
        {"Id": 1},
        {"Id": 2, presence: 1},
        {"Id": 3, presence: 1, "Timing__Span": None},
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for values in rows:
            row = apply_insert_defaults(mapping, "Event", values)
            db.execute(
                "INSERT INTO Event (Id, Timing__present, Timing__Span) VALUES (?, ?, ?)",
                (row["Id"], row.get(presence, 0), row.get("Timing__Span")),
            )
        assert db.execute("SELECT Timing__Span FROM Event ORDER BY Id").fetchall() == [
            (None,),
            ("+PT1M",),
            (None,),
        ]
