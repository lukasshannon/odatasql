"""Read OData spatial primitiveValue literals and spell the result as EWKT."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Protocol


class DoubleLiteral(Protocol):
    """Decoder for one version-specific floating-point coordinate."""

    def __call__(self, text: str, *, version: str | None) -> float:
        """Decode one ordinate using the declaring document's literal grammar."""
        ...


_HEADER = re.compile(r"SRID=([0-9]{1,5})(?:;|%3B)", re.ASCII | re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z]+")
_END_POSITION = re.compile(r"[,)]|%2[Cc9]")
_SHAPES = {
    "POINT",
    "LINESTRING",
    "POLYGON",
    "MULTIPOINT",
    "MULTILINESTRING",
    "MULTIPOLYGON",
    "COLLECTION",
}


def split_srid(text: str, srid: str) -> tuple[int, str]:
    """Read the literal SRID and verify it against the declared facet."""
    match = _HEADER.match(text)
    if match is None:
        raise ValueError("expected SRID=<one to five digits> followed by a semicolon")
    number = int(match[1])
    if srid != "variable" and number != int(srid):
        raise ValueError(f"SRID {number} disagrees with declared SRID {srid}")
    return number, text[match.end() :]


def coordinates(
    position: str, version: str | None, read_double: DoubleLiteral
) -> tuple[float, ...]:
    """Validate the coordinate count and decode each ordinate."""
    values = position.split(" ")
    if version == "4.0" and len(values) != 2:
        raise ValueError("OData 4.0 spatial defaults require exactly two coordinates per position")
    if not 2 <= len(values) <= 4:
        raise ValueError("expected two to four double coordinates")
    return tuple(read_double(value, version=version) for value in values)


class SpatialLiteralReader:
    """Consume one spatial literal and normalize its nested geometry to WKT."""

    def __init__(self, text: str, version: str | None, read_double: DoubleLiteral) -> None:
        self.text = text
        self.offset = 0
        self.version = version
        self.read_double = read_double

    def consume(self, token: str, encoded: str) -> bool:
        """Advance over a delimiter in its literal or URL-encoded form."""
        if self.text.startswith(token, self.offset):
            self.offset += 1
            return True
        if self.text[self.offset : self.offset + 3].upper() == encoded:
            self.offset += 3
            return True
        return False

    def close(self) -> None:
        """Consume a closing parenthesis or report the offset where it was expected."""
        if not self.consume(")", "%29"):
            raise ValueError(f"expected a closing parenthesis at offset {self.offset}")

    def position(self) -> str:
        """Read one coordinate tuple up to the next comma or closing parenthesis."""
        end = _END_POSITION.search(self.text, self.offset)
        stop = end.start() if end else len(self.text)
        position = self.text[self.offset : stop]
        coordinates(position, self.version, self.read_double)
        self.offset = stop
        return position

    def group(
        self,
        read_item: Callable[[], str],
        *,
        minimum: int = 1,
        maximum: int | None = None,
        ring: bool = False,
        literal_open: bool = False,
    ) -> str:
        """Read a delimited group and enforce its component count and optional ring closure."""
        if literal_open and not self.text.startswith("(", self.offset):
            raise ValueError(f"expected '(' at offset {self.offset}")
        if not self.consume("(", "%28"):
            raise ValueError(f"expected an opening parenthesis at offset {self.offset}")
        if minimum == 0 and self.consume(")", "%29"):
            return " EMPTY"
        items = [read_item()]
        while self.consume(",", "%2C"):
            items.append(read_item())
        self.close()
        if len(items) < minimum or (maximum is not None and len(items) > maximum):
            raise ValueError("invalid number of components in spatial literal")
        if ring and items[0] != items[-1]:
            raise ValueError("first and last ring positions must match exactly")
        return "(" + ",".join(items) + ")"

    def point(self) -> str:
        """Read a point containing exactly one position."""
        return self.group(self.position, maximum=1)

    def line(self) -> str:
        """Read a line string containing at least two positions."""
        return self.group(self.position, minimum=2)

    def ring(self) -> str:
        """Read a ring whose first and last positions have identical spelling."""
        return self.group(self.position, ring=True)

    def polygon(self) -> str:
        """Read the polygon's outer ring followed by any inner rings."""
        return self.group(self.ring)

    def geometry(self, expected: str) -> str:
        """Collections can nest to arbitrary depth. Other geometry productions have fixed depth."""
        parts = []
        depth = 0
        shapes = {"POINT": self.point, "LINESTRING": self.line, "POLYGON": self.polygon}
        multi_items = {
            "MULTIPOINT": self.point,
            "MULTILINESTRING": self.line,
            "MULTIPOLYGON": self.polygon,
        }
        while True:
            match = _NAME.match(self.text, self.offset)
            if match is None or (shape := match[0].upper()) not in _SHAPES:
                raise ValueError(f"expected an OData geometry name at offset {self.offset}")
            self.offset = match.end()
            name = "GEOMETRYCOLLECTION" if shape == "COLLECTION" else shape
            if depth == 0 and expected and name != expected:
                raise ValueError(f"expected {expected}, received {name}")
            parts.append(name)
            if shape == "COLLECTION":
                if not self.text.startswith("(", self.offset):
                    raise ValueError(f"expected '(' at offset {self.offset}")
                self.offset += 1
                parts.append("(")
                depth += 1
                continue
            if shape in multi_items:
                parts.append(self.group(multi_items[shape], minimum=0, literal_open=True))
            else:
                parts.append(shapes[shape]())
            while depth and not self.consume(",", "%2C"):
                self.close()
                parts.append(")")
                depth -= 1
            if depth:
                parts.append(",")
            elif self.offset == len(self.text):
                return re.sub("%2[bB]", "+", "".join(parts))
            else:
                raise ValueError(f"unexpected text after geometry at offset {self.offset}")
