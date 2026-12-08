"""Compare stored calendar dates, timestamps, clock times, and durations."""

import sqlite3

from ..edm import Date, DateTimeOffset, Duration, Time, TimeOfDay


def _compare_durations(left: str, right: str) -> int:
    a, b = Duration.total_seconds(left), Duration.total_seconds(right)
    return (a > b) - (a < b)


def _compare_legacy_times(left: str, right: str) -> int:
    """Compare duration-form Edm.Time values, including XML Schema fractional seconds."""
    a, b = Time.total_seconds(left), Time.total_seconds(right)
    return (a > b) - (a < b)


def _compare_dates(left: str, right: str) -> int:
    a, b = Date.to_sql_key(left), Date.to_sql_key(right)
    year_a, year_b = a[:-6], b[:-6]
    if year_a == year_b:
        return (a > b) - (a < b)
    negative_a, negative_b = year_a.startswith("-"), year_b.startswith("-")
    if negative_a != negative_b:
        return -1 if negative_a else 1
    # Compare magnitudes as text so extended years have no integer size limit.
    magnitude_a, magnitude_b = (len(year_a), year_a), (len(year_b), year_b)
    year_order = 1 if magnitude_a > magnitude_b else -1
    return -year_order if negative_a else year_order


def _compare_instants(left: str, right: str) -> int:
    a = DateTimeOffset.instant(left)
    b = DateTimeOffset.instant(right)
    return (a > b) - (a < b)


def _compare_times(left: str, right: str) -> int:
    a, b = TimeOfDay.to_sql_key(left), TimeOfDay.to_sql_key(right)
    return (a > b) - (a < b)


def _compare_local_timestamps(left: str, right: str) -> int:
    """Compare legacy timestamps by local calendar date, then by exact clock time."""
    left_day, left_clock = left.split("T")
    right_day, right_clock = right.split("T")
    return _compare_dates(left_day, right_day) or _compare_times(left_clock, right_clock)


def register_temporal_operations(connection: sqlite3.Connection) -> None:
    """Enable date, timestamp, time-of-day, and elapsed-duration comparisons."""
    connection.create_collation("ODATA_DURATION", _compare_durations)
    connection.create_collation("ODATA_DATE", _compare_dates)
    connection.create_collation("ODATA_DATETIME", _compare_local_timestamps)
    connection.create_collation("ODATA_DATETIMEOFFSET", _compare_instants)
    connection.create_collation("ODATA_TIME", _compare_legacy_times)
    connection.create_collation("ODATA_TIMEOFDAY", _compare_times)
