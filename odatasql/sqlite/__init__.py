"""Compile an OData XML schema into SQLite DDL."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

type MappingReport = dict[str, Any]
type SQLiteValue = str | int | float | bytes | None


def apply_insert_defaults(
    mapping: MappingReport, table: str, values: Mapping[str, SQLiteValue]
) -> dict[str, SQLiteValue]:
    """Apply conditional member and whole-point defaults to a new physical row.

    Use column names from mapping.json and already encoded SQLite bind values.
    Explicit values, including None, take precedence. The input row is unchanged.
    """
    row = dict(values)
    for column, rule in mapping.get("conditional_defaults", {}).get(table, {}).items():
        if column not in row and row.get(rule["presence_column"]) == 1:
            value = rule["value"]
            row[column] = bytes.fromhex(value["hex"]) if isinstance(value, dict) else value
    for rule in mapping.get("point_defaults", {}).get(table, {}).values():
        parent = rule["parent_presence_column"]
        columns = rule["columns"]
        if (parent is None or row.get(parent) == 1) and row.keys().isdisjoint(columns):
            row.update(columns)
    return row
