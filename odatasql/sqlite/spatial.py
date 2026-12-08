"""Connection-local planar XY operations on stored Edm.Geometry values."""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..edm import Geometry
from . import SQLiteValue

if TYPE_CHECKING:
    from shapely.geometry.base import BaseGeometry


def _point(srid: SQLiteValue, x: SQLiteValue, y: SQLiteValue) -> str | None:
    if srid is None or x is None or y is None:
        return None
    if not isinstance(srid, (int, str)) or not re.fullmatch(r"[0-9]+", str(srid)):
        raise ValueError("Expected a nonnegative decimal SRID")
    ordinates = []
    for coordinate in (x, y):
        if coordinate == "-0":
            coordinate = -0.0
        if not isinstance(coordinate, (int, float)) or not math.isfinite(coordinate):
            raise ValueError("Expected a finite planar coordinate")
        ordinates.append(repr(float(coordinate)))
    return f"SRID={str(srid).lstrip('0') or '0'};POINT({' '.join(ordinates)})"


def _read(value: str, from_wkt: Callable[..., BaseGeometry | None]) -> tuple[str, BaseGeometry]:
    """Read a complete EWKT geometry and verify its type and planar validity."""
    from shapely import GeometryCollection

    header, wkt = Geometry.to_sql(value).split(";", 1)
    wkt = wkt.strip(" \t\r\n")
    # Some GEOS versions stop at the first complete geometry, ignoring trailing input.
    depth = 0
    for match in re.finditer(r"[()]", wkt):
        depth += 1 if match[0] == "(" else -1
        if depth < 0 or (depth == 0 and match.end() != len(wkt)):
            raise ValueError("Unexpected text after geometry")
    if depth:
        raise ValueError("Unclosed geometry")
    shape = from_wkt(wkt, on_invalid="ignore")
    if shape is None or not shape.is_valid:
        raise ValueError("Invalid planar geometry")
    if isinstance(shape, GeometryCollection):
        pending = list(shape.geoms)
        while pending:
            child = pending.pop()
            if child.geom_type.upper() not in Geometry.shapes:
                raise ValueError("Unsupported geometry collection member")
            if isinstance(child, GeometryCollection):
                pending.extend(child.geoms)
    return header[5:].lstrip("0") or "0", shape


def register_geometry_operations(connection: sqlite3.Connection) -> None:
    """Register optional Shapely-based operations for Edm.Geometry and its subtypes."""
    try:
        from shapely import from_wkt
        from shapely.errors import ShapelyError
    except ImportError as exc:
        raise ImportError("Install Shapely 2.1 or later for planar geometry queries") from exc

    def is_valid(value: str | None) -> bool | None:
        if value is None:
            return None
        try:
            _read(value, from_wkt)
        except (TypeError, ValueError, ShapelyError, NotImplementedError):
            return False
        return True

    def distance(left: BaseGeometry, right: BaseGeometry) -> float | None:
        if left.is_empty or right.is_empty:
            return None
        return float(left.distance(right))

    def binary(
        operation: Callable[[BaseGeometry, BaseGeometry], float | bool | None],
    ) -> Callable[[str | None, str | None], float | bool | None]:
        def evaluate(left: str | None, right: str | None) -> float | bool | None:
            if left is None or right is None:
                return None
            left_srid, a = _read(left, from_wkt)
            right_srid, b = _read(right, from_wkt)
            if left_srid != right_srid:
                raise ValueError("Planar geometry SRIDs differ")
            return operation(a, b)

        return evaluate

    connection.create_function("odata_geometry_point", 3, _point, deterministic=True)
    connection.create_function("odata_geometry_is_valid", 1, is_valid, deterministic=True)
    connection.create_function(
        "odata_geometry_contains", 2, binary(lambda a, b: bool(a.contains(b))), deterministic=True
    )
    connection.create_function(
        "odata_geometry_intersects",
        2,
        binary(lambda a, b: bool(a.intersects(b))),
        deterministic=True,
    )
    connection.create_function("odata_geometry_distance", 2, binary(distance), deterministic=True)
