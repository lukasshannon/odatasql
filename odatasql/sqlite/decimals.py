"""Exact SQL query operations for decimal values stored as base-ten text."""

from __future__ import annotations

import re
import sqlite3
from decimal import MAX_EMAX, MIN_EMIN, ROUND_HALF_EVEN, Context, Decimal, Inexact, Overflow

from ..edm import Decimal as EdmDecimal

_STORED_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?|-?INF|NaN")


def _number(value: str | int) -> Decimal:
    """Parse a value in the compiler's decimal storage domain."""
    if isinstance(value, int):
        return Decimal(value)
    if not isinstance(value, str) or not _STORED_DECIMAL.fullmatch(value):
        raise ValueError("Expected an integer or stored EDM decimal text")
    return Decimal(value)


def _compare(left: str | int, right: str | int) -> int:
    a, b = _number(left), _number(right)
    if a.is_nan() or b.is_nan():
        # SQLite collations need a total order, including among special values.
        return int(a.is_nan()) - int(b.is_nan())
    return (a > b) - (a < b)


def _add(a: Decimal, b: Decimal) -> Decimal:
    precision = 1
    left_exponent = a.as_tuple().exponent
    right_exponent = b.as_tuple().exponent
    if isinstance(left_exponent, int) and isinstance(right_exponent, int):
        # Include every place from the larger leading digit to the smaller
        # trailing exponent, plus one extra place for a carry.
        exponent = min(left_exponent, right_exponent)
        precision = max(a.adjusted(), b.adjusted()) - exponent + 2
    context = Context(
        prec=precision,
        rounding=ROUND_HALF_EVEN,
        Emin=MIN_EMIN,
        Emax=MAX_EMAX,
        clamp=0,
        traps=[Inexact, Overflow],
    )
    return context.add(a, b)


def _sql_add(left: str | int | None, right: str | int | None) -> str | None:
    if left is None or right is None:
        return None
    return EdmDecimal.to_sql(_add(_number(left), _number(right)))


class _DecimalSum:
    """Accumulate non-null stored decimals without rounding away intermediate digits."""

    def __init__(self) -> None:
        self.total: Decimal | None = None

    def step(self, value: str | int | None) -> None:
        if value is not None:
            number = _number(value)
            self.total = number if self.total is None else _add(self.total, number)

    def finalize(self) -> str | None:
        return None if self.total is None else EdmDecimal.to_sql(self.total)


def register_decimal_operations(connection: sqlite3.Connection) -> None:
    """Enable ODATA_DECIMAL collation, odata_decimal_add and odata_decimal_sum."""
    connection.create_collation("ODATA_DECIMAL", _compare)
    connection.create_function("odata_decimal_add", 2, _sql_add, deterministic=True)
    # The sqlite3 stub restricts finalize() to int. SQLite also accepts decimal TEXT and NULL.
    connection.create_aggregate("odata_decimal_sum", 1, _DecimalSum)  # type: ignore[arg-type]
