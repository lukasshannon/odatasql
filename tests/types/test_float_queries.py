"""Query finite and special floating-point values from compiler-generated SQLite tables."""

import math
import random
import sqlite3
import struct
import sys
from collections.abc import Iterable, Iterator
from contextlib import closing
from fractions import Fraction

import pytest

from odatasql.edm import Double, Single
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.floats import StoredFloat, register_float_operations
from odatasql.sqlite.model import Model


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Example">
        <TypeDefinition Name="Reading" UnderlyingType="Edm.Double"/>
        <EntityType Name="Sample"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Value" Type="Example.Reading"/><Property Name="Values" Type="Collection(Edm.Single)"/>
        </EntityType></Schema></DataServices></Edmx>""")
    ddl, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(ddl)
        register_float_operations(connection)
        yield connection


def write_values(db: sqlite3.Connection, values: Iterable[StoredFloat]) -> None:
    db.executemany(
        "INSERT INTO Sample(Id,Value) VALUES (?,?)",
        [(i, None if v is None else Double.to_sql(v)) for i, v in enumerate(values)],
    )


def test_order_key_sorts_numbers_tokens_and_null_and_supports_an_expression_index(
    db: sqlite3.Connection,
) -> None:
    ordered = [None, "-INF", -5.0, "-0", 0.0, math.ulp(0.0), 1e299, "INF", "NaN"]
    write_values(db, reversed(ordered))
    db.execute("CREATE INDEX by_value ON Sample(odata_float_order_key(Value))")
    query = "SELECT Value FROM Sample ORDER BY odata_float_order_key(Value)"
    # The secondary key makes the two equal signed zeros deterministic.
    assert db.execute(query + ", Id DESC").fetchall() == [(v,) for v in ordered]
    assert db.execute(query + " DESC, Id").fetchall() == [(v,) for v in reversed(ordered)]
    assert any("by_value" in row[-1] for row in db.execute("EXPLAIN QUERY PLAN " + query))
    groups = db.execute("""SELECT count(*) FROM Sample GROUP BY odata_float_order_key(Value)
                           ORDER BY odata_float_order_key(Value)""").fetchall()
    assert groups == [(1,), (1,), (1,), (2,), (1,), (1,), (1,), (1,)]


@pytest.mark.parametrize(
    ("left", "right", "equal", "less"),
    [
        (None, None, 1, 0),
        (None, "-INF", 0, 0),
        ("INF", None, 0, 0),
        ("NaN", "NaN", 0, 0),
        ("NaN", "INF", 0, 0),
        ("-INF", "NaN", 0, 0),
        ("-INF", "-INF", 1, 0),
        ("INF", "INF", 1, 0),
        ("-INF", "INF", 0, 1),
        ("-0", 0, 1, 0),
        (0.0, "-0", 1, 0),
        (-1.0, "-0", 0, 1),
        (1.0, "INF", 0, 1),
    ],
)
def test_odata_filter_predicates(
    left: StoredFloat, right: StoredFloat, equal: int, less: int, db: sqlite3.Connection
) -> None:
    assert db.execute(
        "SELECT odata_float_eq(?1,?2),odata_float_lt(?1,?2)", (left, right)
    ).fetchone() == (equal, less)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], None),
        ([None, None], None),
        (["-0", None, "-0"], "-0"),
        (["-0", 0.0], 0.0),
        ([-2.5, 2.5, "-0"], 0.0),
        ([1e300, 1, -1e300], 1.0),
        ([sys.float_info.max, sys.float_info.max, -sys.float_info.max], sys.float_info.max),
        ([sys.float_info.max] * 2, "INF"),
        ([-sys.float_info.max] * 2, "-INF"),
        ([1, 2**-53], 1.0),
        ([1, 2**-53, math.ulp(0.0)], math.nextafter(1, 2)),
        (["-INF", 2], "-INF"),
        (["INF", "INF"], "INF"),
        (["INF", "-INF"], "NaN"),
        (["NaN", 1.0], "NaN"),
    ],
)
def test_sum_skips_nulls_and_rounds_only_the_final_finite_sum(
    db: sqlite3.Connection, values: Iterable[StoredFloat], expected: StoredFloat
) -> None:
    write_values(db, values)
    for direction in ("ASC", "DESC"):
        sql = (
            f"SELECT odata_float_sum(Value) FROM (SELECT Value FROM Sample ORDER BY Id {direction})"
        )
        assert db.execute(sql).fetchone() == (expected,)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], None),
        ([None, None], None),
        ([None, "-0", "-0"], "-0"),
        (["-0", 0], 0.0),
        ([sys.float_info.max] * 2, sys.float_info.max),
        ([1e300, 1.0, -1e300], 1 / 3),
        ([-math.ulp(0.0), 0.0, 0.0], "-0"),
        ([None, 4, 7], 5.5),
        (["INF", 3], "INF"),
        (["-INF", -2], "-INF"),
        (["INF", "-INF"], "NaN"),
        (["NaN"], "NaN"),
    ],
)
def test_average_rounds_after_dividing_by_the_non_null_count(
    db: sqlite3.Connection, values: Iterable[StoredFloat], expected: StoredFloat
) -> None:
    write_values(db, values)
    assert db.execute("SELECT odata_float_avg(Value) FROM Sample").fetchone() == (expected,)


def test_grouped_sum_promotes_encoded_single_collection_values_to_double(
    db: sqlite3.Connection,
) -> None:
    write_values(db, [0] * 3)
    groups: list[list[StoredFloat]] = [
        [16777217.0, 1.0, -16777216.0],
        [None, "-INF", "INF"],
        [None],
    ]
    rows = [
        (key, ordinal, None if v is None else Single.to_sql(v))
        for key, values in enumerate(groups)
        for ordinal, v in enumerate(values)
    ]
    db.executemany("INSERT INTO Sample__Values VALUES (?,?,?)", rows)
    assert (
        db.execute("""SELECT owner__Id,odata_float_sum(value) FROM Sample__Values
                         GROUP BY owner__Id ORDER BY owner__Id""").fetchall()
        == [(0, 1.0), (1, "NaN"), (2, None)]
    )


def test_binary32_storage_matches_ieee_values_and_their_binary64_neighbors(
    db: sqlite3.Connection,
) -> None:
    db.execute("INSERT INTO Sample(Id) VALUES (1)")
    write = "INSERT OR IGNORE INTO Sample__Values VALUES (1,?,?)"
    rng = random.Random(44713)
    # Check both edges and an interior significand in every finite exponent.
    for exponent in range(255):
        for mantissa in (0, 1, rng.randrange(1, 2**23), 2**23 - 1):
            bits = (exponent << 23) | mantissa
            single = struct.unpack(">f", bits.to_bytes(4, "big"))[0]
            for sign in (1, -1):
                value = sign * single
                assert db.execute(write, (0, value)).rowcount == 1
                db.execute("DELETE FROM Sample__Values")
                for neighbor in (math.nextafter(value, -math.inf), math.nextafter(value, math.inf)):
                    assert db.execute(write, (0, neighbor)).rowcount == 0, neighbor


def test_direct_integer_writes_must_fit_the_declared_float_exactly(db: sqlite3.Connection) -> None:
    db.execute("INSERT INTO Sample VALUES (1,?)", (2**53,))
    db.execute("INSERT INTO Sample__Values VALUES (1,0,?)", (2**24,))
    for sql, value in (
        ("UPDATE Sample SET Value=?", 2**53 + 1),
        ("UPDATE Sample__Values SET value=?", 2**24 + 1),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(sql, (value,))
        db.execute(sql, (-(2**63),))
        db.execute(sql, (float("inf"),))
    db.execute("UPDATE Sample__Values SET value=?", (Single.to_sql(2**24 + 1),))
    assert db.execute("SELECT value FROM Sample__Values").fetchone() == (2**24,)


def test_finite_sum_matches_an_exact_rational_reference(db: sqlite3.Connection) -> None:
    rng = random.Random(41370)
    values = [math.ldexp(rng.uniform(-1, 1), rng.randrange(-1074, 1000)) for _ in range(500)]
    expected = float(sum(Fraction.from_float(value) for value in values))
    write_values(db, values)
    assert db.execute("SELECT odata_float_sum(Value) FROM Sample").fetchone() == (expected,)


@pytest.mark.parametrize("bad", ["12.5", "nan", "0", b"-INF"])
def test_functions_reject_values_outside_the_storage_contract(
    db: sqlite3.Connection, bad: bytes | str
) -> None:
    for expression in (
        "odata_float_eq(NULL,?)",
        "odata_float_lt(?,NULL)",
        "odata_float_order_key(?)",
        "odata_float_sum(?)",
        "odata_float_avg(?)",
    ):
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELECT " + expression, (bad,))


def test_registration_is_connection_local(db: sqlite3.Connection) -> None:
    with closing(sqlite3.connect(":memory:")) as other:
        with pytest.raises(sqlite3.OperationalError, match="no such function"):
            other.execute("SELECT odata_float_order_key(1)")
        register_float_operations(other)
        assert other.execute("SELECT odata_float_eq('-0',0)").fetchone() == (1,)
