"""SQLite predicates, ordering and summation for stored Edm.Single and Edm.Double."""

from __future__ import annotations

import math
import sqlite3

from ..edm import Double

type StoredFloat = str | float | int | None


def _number(value: StoredFloat) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) or value in ("-0", "-INF", "INF", "NaN"):
        return Double.from_sql(value)
    raise ValueError("Expected a SQLite number or an EDM floating-point storage token")


def _equal(left: StoredFloat, right: StoredFloat) -> bool:
    return _number(left) == _number(right)


def _less_than(left: StoredFloat, right: StoredFloat) -> bool:
    left, right = _number(left), _number(right)
    return left is not None and right is not None and left < right


def _order_key(value: StoredFloat) -> float | str | None:
    number = _number(value)
    # SQLite orders NULL before numbers and numbers before text. A NaN
    # passed back as a Python float would be converted to SQL NULL.
    return "NaN" if number is not None and math.isnan(number) else number


# Every finite binary64 value is an integer multiple of this reciprocal.
_DENOMINATOR = 1 << 1074


class _FloatSum:
    """Sum finite binary64 values in integer units and track exceptional values separately."""

    def __init__(self) -> None:
        self.units = 0
        self.count = 0
        self.special: float | None = None
        self.only_negative_zero = True

    def step(self, value: StoredFloat) -> None:
        number = _number(value)
        if number is None:
            return
        self.count += 1
        if not math.isfinite(number):
            self.special = number if self.special is None else self.special + number
            return
        numerator, denominator = number.as_integer_ratio()
        units = numerator << (_DENOMINATOR.bit_length() - denominator.bit_length())
        self.units += units
        if number != 0 or math.copysign(1, number) > 0:
            self.only_negative_zero = False

    def result(self, divisor: int) -> float | str | None:
        """Round the exact accumulator once and preserve exceptional IEEE values."""
        if self.special is not None:
            return Double.to_sql(self.special)
        if self.count == 0:
            return None
        if self.only_negative_zero:
            return "-0"
        # Round once, after cancellation. Overflow of an intermediate sum
        # must not lose a later finite result.
        try:
            return Double.to_sql(self.units / (_DENOMINATOR * divisor))
        except OverflowError:
            return "INF" if self.units > 0 else "-INF"

    def finalize(self) -> float | str | None:
        return self.result(1)


class _FloatAverage(_FloatSum):
    def finalize(self) -> float | str | None:
        return self.result(self.count)


def register_float_operations(connection: sqlite3.Connection) -> None:
    """Register floating-point filter predicates, sort key, sum and average."""
    connection.create_function("odata_float_eq", 2, _equal, deterministic=True)
    connection.create_function("odata_float_lt", 2, _less_than, deterministic=True)
    connection.create_function("odata_float_order_key", 1, _order_key, deterministic=True)
    # The sqlite3 stub restricts finalize() to int. SQLite also accepts REAL, TEXT and NULL.
    connection.create_aggregate("odata_float_sum", 1, _FloatSum)  # type: ignore[arg-type]
    connection.create_aggregate("odata_float_avg", 1, _FloatAverage)  # type: ignore[arg-type]
