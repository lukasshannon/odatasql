"""Verify exact decimal SQL operations on separate SQLite connections."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from decimal import Inexact, localcontext

import pytest

from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.decimals import register_decimal_operations


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as connection:
        register_decimal_operations(connection)
        connection.execute("CREATE TABLE amounts (amount TEXT) STRICT")
        yield connection


def test_decimal_collation_compares_values_and_groups_alternate_spellings(
    db: sqlite3.Connection,
) -> None:
    values = [
        "1.00",
        "-INF",
        "9007199254740993",
        "-10",
        "NaN",
        "-2",
        "0",
        "-0.000",
        "INF",
        "9007199254740992.99999999999",
        "1.0",
    ]
    db.executemany("INSERT INTO amounts VALUES (?)", [(v,) for v in values])
    groups = db.execute("""SELECT min(amount COLLATE BINARY), count(*) FROM amounts
        GROUP BY amount COLLATE ODATA_DECIMAL ORDER BY amount COLLATE ODATA_DECIMAL""").fetchall()
    assert groups == [
        ("-INF", 1),
        ("-10", 1),
        ("-2", 1),
        ("-0.000", 2),
        ("1.0", 2),
        ("9007199254740992.99999999999", 1),
        ("9007199254740993", 1),
        ("INF", 1),
        ("NaN", 1),
    ]


def test_addition_and_sum_are_exact_even_with_a_small_application_context(
    db: sqlite3.Connection,
) -> None:
    whole = "9" * 60
    with localcontext() as context:
        context.prec = 2
        context.Emax = 3
        context.traps[Inexact] = True
        db.executemany(
            "INSERT INTO amounts VALUES (?)", [(whole,), ("0.00001",), (None,), ("-" + whole,)]
        )
        assert db.execute("SELECT odata_decimal_sum(amount) FROM amounts").fetchone() == (
            "0.00001",
        )
        assert db.execute("SELECT odata_decimal_add(?,1)", (whole,)).fetchone() == ("1" + "0" * 60,)
        assert db.execute("SELECT odata_decimal_add('0.10','0.200')").fetchone() == ("0.300",)


@pytest.mark.parametrize(
    ("left", "right", "result"),
    [
        ("-INF", "1", "-INF"),
        ("INF", "-INF", "NaN"),
        ("INF", "INF", "INF"),
        ("NaN", "-12", "NaN"),
        (None, "1", None),
    ],
)
def test_decimal_add_special_values_and_null(
    db: sqlite3.Connection, left: str | None, right: str, result: str | None
) -> None:
    assert db.execute("SELECT odata_decimal_add(?,?)", (left, right)).fetchone() == (result,)


def test_decimal_sum_returns_null_for_no_values(db: sqlite3.Connection) -> None:
    assert db.execute("SELECT odata_decimal_sum(amount) FROM amounts").fetchone() == (None,)
    db.execute("INSERT INTO amounts VALUES (NULL)")
    assert db.execute("SELECT odata_decimal_sum(amount) FROM amounts").fetchone() == (None,)


@pytest.mark.parametrize("value", [0.1, "1e999999999", "2.0x", b"0.1"])
def test_decimal_functions_reject_inputs_that_are_not_stored_decimal_values(
    db: sqlite3.Connection, value: SQLiteValue
) -> None:
    for query in ("SELECT odata_decimal_add(?,1)", "SELECT odata_decimal_sum(?)"):
        with pytest.raises(sqlite3.OperationalError):
            db.execute(query, (value,))
