"""OData primitive definitions and their SQLite storage contracts.

Codecs take decoded EDM values (or lossless lexical values for decimal,
temporal, and spatial types). SQL NULL is handled by the enclosing property.
"""

from __future__ import annotations

import base64
import binascii
import calendar
import math
import re
import struct
import uuid
from abc import ABC, abstractmethod
from collections.abc import Buffer, Iterable, Iterator, Mapping
from datetime import datetime, timedelta
from decimal import Context, InvalidOperation
from decimal import Decimal as DecimalNumber
from typing import Any
from xml.etree.ElementTree import Element

from odatasql.schema.expressions import has_constant_annotation
from odatasql.schema.spatial_literals import SpatialLiteralReader, coordinates, split_srid


class PrimitiveType:
    """Base class for OData primitive values."""

    csdl_facets: frozenset[str] = frozenset()
    notes: tuple[str, ...] = ()
    sql_type: str
    edm_name = "Edm.PrimitiveType"

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        cls.edm_name = "Edm." + cls.__name__

    @classmethod
    def checks(
        cls, column: str, facets: Mapping[str, str], annotations: Iterable[Element]
    ) -> list[str]:
        """Return SQL predicates for this type's value domain and declared facets."""
        return []

    @classmethod
    def to_sql(cls, value: Any) -> Any:
        """Encode a Python value in the SQLite representation of this EDM type."""
        return value

    @classmethod
    def from_sql(cls, value: Any) -> Any:
        """Decode a stored value using the concrete primitive's representation."""
        return value


def _nonnegative_digits(value: str, facet: str) -> str:
    """Return canonical digits for an XML nonNegativeInteger, including signed zero."""
    match = re.fullmatch(r"([+-]?)([0-9]+)", value.strip(" \t\r\n"))
    if match:
        digits = match[2].lstrip("0") or "0"
        if match[1] != "-" or digits == "0":
            return digits
    raise ValueError(f"Invalid {facet}: {value!r}")


def max_length_digits(facets: Mapping[str, str], *, legacy: bool = False) -> str | None:
    """Validate the XML integer without imposing Python's decimal string conversion limit."""
    length = facets.get("MaxLength")
    if length is None or length == ("Max" if legacy else "max"):
        return None
    digits = _nonnegative_digits(length, "MaxLength")
    if digits == "0" and not legacy:
        raise ValueError(f"Invalid MaxLength: {length!r}")
    return digits


def max_length(facets: Mapping[str, str], *, legacy: bool = False) -> int | None:
    """Return the declared character or byte limit, or None for an unbounded value."""
    digits = max_length_digits(facets, legacy=legacy)
    return None if digits is None else int(DecimalNumber(digits))


def _length_checks(
    measure: str, facets: Mapping[str, str], annotations: Iterable[Element], legacy: bool
) -> list[str]:
    limit = max_length_digits(facets, legacy=legacy)
    if limit is None:
        return []
    fixed = facets.get("FixedLength") in ("true", "1") or has_constant_annotation(
        annotations, "Semantics.FixedLength", "Bool", "true"
    )
    # SQLite length results are signed 64-bit integers. A larger fixed length
    # admits only NULL, while a larger upper bound admits every storable length.
    maximum = "9223372036854775807"
    if (len(limit), limit) > (len(maximum), maximum):
        return [f"{measure} IS NULL"] if fixed else []
    return [f"{measure} {'=' if fixed else '<='} {limit}"]


class Binary(PrimitiveType):
    """Binary data."""

    csdl_facets = frozenset({"MaxLength"})
    sql_type = "BLOB"

    @classmethod
    def checks(
        cls,
        c: str,
        facets: Mapping[str, str],
        annotations: Iterable[Element],
        *,
        legacy: bool = False,
    ) -> list[str]:
        """Constrain the byte length of the BLOB using the declared length facets."""
        if "Unicode" in facets:
            raise ValueError(f"Unicode is not applicable to {cls.edm_name}")
        return _length_checks(f"length({c})", facets, annotations, legacy)

    @classmethod
    def to_sql(cls, value: Buffer) -> bytes:
        """Copy bytes-like content to an immutable SQLite BLOB value."""
        if type(value) is bytes:
            return value
        try:
            with memoryview(value) as view:
                return view.tobytes()
        except TypeError as exc:
            raise TypeError("Expected binary content") from exc

    @classmethod
    def from_sql(cls, value: Buffer) -> bytes:
        """Read SQLite BLOB content as immutable bytes."""
        return cls.to_sql(value)

    @staticmethod
    def from_base64url(text: str) -> bytes:
        """Decode an OData v4 binaryValue, accepting its padded and unpadded spellings."""
        try:
            encoded = text.encode("ascii")
            padded = encoded + b"=" * (-len(encoded) % 4)
            value = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (UnicodeEncodeError, binascii.Error) as exc:
            raise ValueError("Invalid OData base64url binary value") from exc
        # The decoder also accepts the standard alphabet and nonzero unused bits.
        canonical = base64.urlsafe_b64encode(value)
        if encoded not in (canonical, canonical.rstrip(b"=")):
            raise ValueError("Invalid OData base64url binary value")
        return value

    @classmethod
    def to_base64url(cls, value: Buffer) -> str:
        """Encode decoded binary content for an OData v4 payload."""
        return base64.urlsafe_b64encode(cls.to_sql(value)).rstrip(b"=").decode("ascii")

    @staticmethod
    def from_base64(text: str) -> bytes:
        """Decode the standard, padded Base64 used in OData v2 JSON payloads."""
        try:
            value = base64.b64decode(text, validate=True)
        except ValueError as exc:
            raise ValueError("Invalid standard Base64 binary value") from exc
        if base64.b64encode(value).decode("ascii") != text:
            raise ValueError("Invalid standard Base64 binary value")
        return value

    @classmethod
    def to_base64(cls, value: Buffer) -> str:
        """Serialize SQLite BLOB content for a standard Base64 payload."""
        return base64.b64encode(cls.to_sql(value)).decode("ascii")

    @staticmethod
    def from_legacy_default(text: str) -> bytes:
        """Read the 0x-prefixed hexadecimal binary default used by Entity Framework CSDL."""
        if not re.fullmatch(r"0[xX][a-fA-F0-9]+", text):
            raise ValueError("Expected a 0x-prefixed hexadecimal binary default in legacy CSDL")
        digits = text[2:]
        return bytes.fromhex(digits.zfill(len(digits) + len(digits) % 2))


class Stream(Binary):
    """Binary data stream. Store the stream content as a SQLite BLOB."""


def _literal_signs(text: str) -> str:
    # Both OData 4.0 and 4.01 use the shared ABNF SIGN rule in numeric values.
    return text.replace("%2B", "+").replace("%2b", "+")


def _real_literal(text: str, *, extended: bool) -> str:
    if extended and text in ("NaN", "INF", "-INF"):
        return text
    text = _literal_signs(text)
    pattern = r"[+-]?[0-9]+(?:\.[0-9]+)?"
    if extended:
        pattern += r"(?:[eE][+-]?[0-9]+)?"
    if not re.fullmatch(pattern, text):
        raise ValueError("Expected an OData numeric literal")
    return text


class Boolean(PrimitiveType):
    """Binary-valued logic."""

    sql_type = "INTEGER"

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Restrict the INTEGER column to zero or one."""
        return [f"{c} BETWEEN 0 AND 1"]

    @classmethod
    def to_sql(cls, value: bool | str | int) -> int:
        """Encode a supported boolean value as SQLite zero or one."""
        if not isinstance(value, (int, str)):
            raise TypeError("Expected a boolean, integer, or boolean string")
        if value in (1, "1", "true"):
            return 1
        if value in (0, "0", "false"):
            return 0
        raise ValueError("Expected true, false, 1, or 0")

    @classmethod
    def from_literal(cls, text: str, *, version: str | None = "4.01") -> bool:
        """Parse the ASCII words true and false case-insensitively."""
        if text.isascii() and text.lower() in ("true", "false"):
            return text.lower() == "true"
        raise ValueError("Expected true or false")

    @classmethod
    def from_sql(cls, value: int) -> bool:
        """Interpret a stored integer as a Python boolean."""
        if not isinstance(value, int):
            raise TypeError("Expected a SQLite integer")
        return bool(cls.to_sql(value))


class Integer(PrimitiveType):
    """Encode bounded EDM integers and enforce the same range on SQLite writes."""

    minimum: int
    maximum: int
    sql_type = "INTEGER"

    @classmethod
    def from_literal(cls, text: str, *, version: str | None = "4.01") -> int:
        """Check the literal's sign and digit count before applying the EDM integer range."""
        sign = "[+-]?" if cls.minimum < 0 else ""
        normalized = _literal_signs(text)
        max_digits = len(str(cls.maximum))
        if not re.fullmatch(rf"{sign}[0-9]{{1,{max_digits}}}", normalized):
            raise ValueError(f"Invalid {cls.edm_name} integer literal")
        return cls.to_sql(normalized)

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Constrain the column to the inclusive range of this EDM integer type."""
        return [f"{c} BETWEEN {cls.minimum} AND {cls.maximum}"]

    @classmethod
    def to_sql(cls, value: str | int) -> int:
        """Convert decimal text or an integer and reject values outside this type's range."""
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise TypeError("Expected an integer")
        if isinstance(value, str):
            value = value.strip(" \t\r\n")
            if not re.fullmatch(r"[+-]?[0-9]+", value):
                raise ValueError(f"Invalid {cls.edm_name} integer text")
            # Discard leading zeros before converting, including for very long XML defaults.
            magnitude = value.lstrip("+-").lstrip("0") or "0"
            if len(magnitude) > len(str(cls.maximum)):
                raise ValueError(f"Outside {cls.__name__} range: {value}")
            number = -int(magnitude) if value.startswith("-") else int(magnitude)
        else:
            number = value
        if not cls.minimum <= number <= cls.maximum:
            raise ValueError(f"Outside {cls.__name__} range: {value}")
        return number

    @classmethod
    def from_sql(cls, value: int) -> int:
        """Read a SQLite INTEGER within the declared EDM type's range."""
        if not isinstance(value, int):
            raise TypeError("Expected a SQLite integer")
        return cls.to_sql(value)


class Floating(PrimitiveType):
    """Convert IEEE floating-point values, including signed zero and non-finite values."""

    format: str
    sql_type = "ANY"
    notes = ("Bind finite values as numbers. Use the codec for NaN, infinities and negative zero.",)

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Allow exact binary64 numeric bindings and the special floating-point text tokens."""
        # STRICT ANY retains integer bindings. Some 64-bit integers cannot be
        # represented exactly by a binary64 value.
        numeric = f"(typeof({c}) IN ('integer','real') AND {c}=CAST({c} AS REAL))"
        return [f"({c} IS NULL OR {numeric} OR {c} IN ('NaN','INF','-INF','-0'))"]

    @classmethod
    def to_sql(cls, value: str | float | int) -> float | str:
        """Preserve IEEE exceptions and signed zero with SQLite-safe storage tokens."""
        if isinstance(value, bool) or not isinstance(value, (str, float, int)):
            raise TypeError(f"Expected a number or text for {cls.edm_name}")
        number = float(value)
        if isinstance(value, str) and math.isinf(number):
            if value.strip().lower().lstrip("+-") not in ("inf", "infinity"):
                raise OverflowError(f"Finite value exceeds {cls.edm_name} range")
        number = struct.unpack(cls.format, struct.pack(cls.format, number))[0]
        if math.isnan(number):
            return "NaN"
        if math.isinf(number):
            return "INF" if number > 0 else "-INF"
        if number == 0 and math.copysign(1, number) < 0:
            return "-0"
        return number

    @classmethod
    def from_literal(cls, text: str, *, version: str | None = "4.01") -> float:
        """Round the literal to the declared IEEE format and reject finite overflow."""
        normalized = _real_literal(text, extended=True)
        try:
            return cls.from_sql(cls.to_sql(normalized))
        except OverflowError as exc:
            raise ValueError(f"Finite value exceeds {cls.edm_name} range") from exc

    @classmethod
    def from_sql(cls, value: str | float | int) -> float:
        """Restore the Python float, including signed zero, infinities, and NaN."""
        return float(value)


class Single(Floating):
    """IEEE 754 binary32 floating-point number."""

    format = ">f"

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Require numeric values to be exactly representable in binary32."""
        magnitude = f"abs(CAST({c} AS REAL))"
        # Binary64 has 53 significand bits, binary32 has 24. At 2**29 times
        # the magnitude, adjacent binary64 numbers are one binary32 step
        # apart. Adding then subtracting that shift retains exactly the values
        # on the binary32 grid. Anchor the shift at the smallest normal for
        # subnormals, whose spacing is fixed at 2**-149.
        shift = f"(536870912.0 * max({magnitude},1.1754943508222875e-38))"
        exact = f"(({shift}+{magnitude})-{shift}={magnitude})"
        domain = f"({magnitude}<=3.4028234663852886e38 AND {exact})"
        return [
            *super().checks(c, facets, annotations),
            f"(typeof({c}) NOT IN ('integer','real') OR {magnitude}=1e999 OR {domain})",
        ]


class Double(Floating):
    """IEEE 754 binary64 floating-point number."""

    format = ">d"


def require_unicode_text(text: str, location: str) -> None:
    """Reject unpaired surrogates before publishing UTF-8 files or SQLite TEXT."""
    try:
        str.encode(text, "utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(
            f"{location}: unpaired Unicode surrogate at character {exc.start}"
        ) from exc


class String(PrimitiveType):
    """Sequence of Unicode code points."""

    csdl_facets = frozenset({"MaxLength", "Unicode"})
    sql_type = "TEXT"

    @staticmethod
    def allows_unicode(facets: Mapping[str, str], *, legacy: bool = False) -> bool:
        """Read the Unicode facet using the boolean spellings for this CSDL version."""
        unicode = facets.get("Unicode", "true")
        allowed = ("true", "false", "1", "0") if legacy else ("true", "false")
        if unicode not in allowed:
            raise ValueError(f"Invalid Unicode facet: {unicode!r}")
        return unicode in ("true", "1")

    @classmethod
    def checks(
        cls,
        c: str,
        facets: Mapping[str, str],
        annotations: Iterable[Element],
        *,
        legacy: bool = False,
    ) -> list[str]:
        """Build character-count and ASCII predicates from the string facets."""
        unicode_allowed = cls.allows_unicode(facets, legacy=legacy)
        # instr counts code points across NUL. Replacing U+0001 with one space
        # makes an appended U+0001 a unique end marker for the uncommon NUL case.
        end = f"instr(replace({c}, char(1), ' ') || char(1), char(1)) - 1"
        length = f"(CASE WHEN instr({c}, char(0)) THEN {end} ELSE length({c}) END)"
        checks = _length_checks(length, facets, annotations, legacy)
        if not unicode_allowed:
            # GLOB checks through the first NUL. The recipe adds a write trigger
            # to check the encoded bytes of strings containing NUL.
            checks.append(f"{c} NOT GLOB ('*[^' || char(1) || '-' || char(127) || ']*')")
        return checks

    @classmethod
    def to_sql(cls, value: str) -> str:
        """Accept a Python string for binding as SQLite TEXT."""
        if not isinstance(value, str):
            raise TypeError("Expected a Unicode string")
        require_unicode_text(value, cls.edm_name)
        return value

    @classmethod
    def from_sql(cls, value: str) -> str:
        """Read SQLite TEXT while preserving every Unicode character."""
        return cls.to_sql(value)


class Temporal(PrimitiveType):
    """Preserve temporal literals as text and validate their fractional precision."""

    sql_type = "TEXT"
    pattern: str
    glob: str
    csdl_facets = frozenset({"Precision"})
    notes = (
        "ISO text preserves fractional digits and offsets. Use the codec for lexical and calendar validation.",
    )

    @classmethod
    def precision(cls, facets: Mapping[str, str]) -> int:
        """Read the permitted fractional-second digit count, defaulting to zero."""
        raw = facets.get("Precision", "0").strip(" \t\r\n")
        if not re.fullmatch(r"[+-]?[0-9]+", raw) or not 0 <= DecimalNumber(raw) <= 12:
            raise ValueError(f"Invalid {cls.edm_name} Precision: {raw!r}")
        return int(DecimalNumber(raw))

    @classmethod
    def from_literal(cls, text: str) -> str:
        """Read a temporal primitiveValue, including the escaped positive sign in OData 4."""
        return cls.to_sql(_literal_signs(text))

    @classmethod
    def validate_precision(cls, value: str, facets: Mapping[str, str], name: str) -> None:
        """Reject a default with more fractional digits than the property permits."""
        fraction = cls._parse(value).get("fraction") or ""
        if len(fraction) > cls.precision(facets):
            raise ValueError(f"{name}: {cls.edm_name} DefaultValue exceeds Precision")

    @classmethod
    def _parse(cls, value: str) -> dict[str, str]:
        value = String.to_sql(value)
        match = re.fullmatch(cls.pattern, value)
        if not match:
            raise ValueError(f"Invalid {cls.__name__}: {value}")
        parts = match.groupdict(default="")
        if "year" in parts:
            # Leap years repeat every 400 years, including before year zero.
            year = int(parts["year"][-4:])
            month, day = int(parts["month"]), int(parts["day"])
            if not 1 <= month <= 12 or not 1 <= day <= calendar.monthrange(year, month)[1]:
                raise ValueError(f"Invalid calendar date: {value}")
        return parts

    @classmethod
    def to_sql(cls, value: str) -> str:
        """Validate the temporal value and preserve its original spelling for ordinary columns."""
        cls._parse(value)
        return value

    @classmethod
    def from_sql(cls, value: str) -> str:
        """Validate stored temporal text and preserve its offset, units and fractional digits."""
        return cls.to_sql(value)

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Match the SQLite text against this type's storage pattern."""
        return [f"{c} GLOB '{cls.glob}'"]


DATE = r"(?P<year>-?(?:[0-9]{4}|[1-9][0-9]{4,}))-(?P<month>[0-9]{2})-(?P<day>[0-9]{2})"
HOUR_MINUTE = r"(?P<hour>[01][0-9]|2[0-3]):(?P<minute>[0-5][0-9])"
FRACTION = r"(?:\.(?P<fraction>[0-9]{1,12}))?"
CLOCK = HOUR_MINUTE + r"(?::(?P<second>[0-5][0-9])" + FRACTION + ")?"
ZONE = r"(?P<zone>Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"


def _calendar_checks(c: str, end: str) -> list[str]:
    """Validate the Gregorian date ending just before the given SQL position."""
    year = f"substr({c},1,{end}-7)"
    digits = f"ltrim({year},'-')"
    month = f"substr({c},{end}-5,2)"
    day = f"substr({c},{end}-2,2)"
    y = f"CAST(substr({digits},-4) AS INTEGER)"
    leap = f"({y}%4=0 AND ({y}%100<>0 OR {y}%400=0))"
    days = (
        f"CASE WHEN {month}='02' THEN 28+{leap} WHEN {month} IN ('04','06','09','11')"
        " THEN 30 ELSE 31 END"
    )
    return [
        f"instr({c},char(0))=0",
        f"{year} NOT GLOB '--*' AND {digits} NOT GLOB '*[^0-9]*'",
        f"(length({digits})=4 OR (length({digits})>4 AND substr({digits},1,1)<>'0'))",
        f"substr({c},{end}-6,6) GLOB '-[0-1][0-9]-[0-3][0-9]'",
        f"{month} BETWEEN '01' AND '12' AND CAST({day} AS INTEGER) BETWEEN 1 AND {days}",
    ]


class Date(Temporal):
    """Date without a time-zone offset."""

    csdl_facets = frozenset()
    pattern = DATE
    glob = "*[0-9]-[0-9][0-9]-[0-9][0-9]"
    notes = ("Gregorian calendar date stored as text. Use ODATA_DATE for chronological ordering.",)

    @classmethod
    def to_sql_key(cls, value: str) -> str:
        """Canonicalize both spellings of year zero to the unsigned form."""
        parts = cls._parse(value)
        return value[1:] if parts["year"] == "-0000" else value

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Build SQLite predicates for Gregorian calendar dates."""
        if "Precision" in facets:
            raise ValueError("Precision is not applicable to Edm.Date")
        return _calendar_checks(c, f"(length({c})+1)")

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Exclude negative year zero from a canonical date key."""
        return [f"{c} NOT GLOB '-0000-*'"]


MINUTE_GLOB = "[0-2][0-9]:[0-5][0-9]"


def _clock_checks(clock: str, precision: int) -> list[str]:
    second = MINUTE_GLOB + ":[0-5][0-9]"
    forms = [f"{clock} GLOB '{MINUTE_GLOB}'", f"{clock} GLOB '{second}'"]
    if precision:
        fraction = f"substr({clock},10)"
        forms.append(
            f"({clock} GLOB '{second}.*' AND length({fraction}) BETWEEN 1 AND {precision}"
            f" AND {fraction} NOT GLOB '*[^0-9]*')"
        )
    return [f"substr({clock},1,2)<='23'", "(" + " OR ".join(forms) + ")"]


class TimeOfDay(Temporal):
    """Clock time with up to twelve fractional second digits."""

    pattern = CLOCK
    glob = MINUTE_GLOB + "*"

    @classmethod
    def to_sql_key(cls, value: str) -> str:
        """Include whole seconds and remove trailing fractional zeros for key comparisons."""
        parts = cls._parse(value)
        clock = f"{parts['hour']}:{parts['minute']}:{parts['second'] or '00'}"
        fraction = (parts["fraction"] or "").rstrip("0")
        return clock + "." + fraction if fraction else clock

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Validate clock fields and enforce fractional precision on SQLite writes."""
        return [f"instr({c},char(0))=0", *_clock_checks(c, cls.precision(facets))]

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Require seconds and exclude redundant fractional zeros from a time key."""
        return [f"length({c}) >= 8", f"(length({c}) = 8 OR substr({c},-1) <> '0')"]


class DateTime(Temporal):
    """Legacy OData date and time without an offset."""

    pattern = DATE + "T" + CLOCK
    glob = Date.glob + "T" + TimeOfDay.glob
    notes = ("SQLite validates the local Gregorian date, clock fields and fractional precision.",)

    @classmethod
    def to_sql_key(cls, value: str) -> str:
        """Canonicalize a local timestamp without applying a time-zone conversion."""
        day, _, clock = String.to_sql(value).partition("T")
        return f"{Date.to_sql_key(day)}T{TimeOfDay.to_sql_key(clock)}"

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Require canonical date and clock components for SQLite key equality."""
        clock = f"substr({c},instr({c},'T')+1)"
        return [*Date.key_checks(c), *TimeOfDay.key_checks(clock)]

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Validate both components of an offset-free timestamp in ordinary SQLite."""
        separator = f"instr({c},'T')"
        clock = f"substr({c},{separator}+1)"
        return [
            f"{separator}>0",
            *_calendar_checks(c, separator),
            *_clock_checks(clock, cls.precision(facets)),
        ]


class DateTimeOffset(DateTime):
    """Date and time with time-zone offset."""

    pattern = "(?ai)" + DateTime.pattern + ZONE
    notes = ("Calendar, clock, offset, and fractional precision are checked by SQLite.",)

    @classmethod
    def instant(cls, value: str) -> tuple[int, str]:
        """UTC year and within-year timestamp suitable for exact comparisons."""
        parts = cls._parse(value)
        year = int(DecimalNumber(parts["year"]))
        # Gregorian dates repeat every 400 years. Normalize within a cycle
        # where datetime can also represent the day before and the day after.
        cycle_year = 2000 + year % 400
        utc = datetime(
            cycle_year,
            int(parts["month"]),
            int(parts["day"]),
            int(parts["hour"]),
            int(parts["minute"]),
            int(parts["second"] or 0),
        )
        zone = parts["zone"].upper()
        if zone != "Z":
            offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[4:]))
            utc += -offset if zone[0] == "+" else offset
        stamp = utc.isoformat()[5:]
        fraction = (parts["fraction"] or "").rstrip("0")
        if fraction:
            stamp += "." + fraction
        return year + utc.year - cycle_year, stamp

    @staticmethod
    def year_text(year: int) -> str:
        """Write a signed calendar year, including years beyond Python's int-to-str limit."""
        sign = "-" if year < 0 else ""
        return sign + str(DecimalNumber(abs(year))).zfill(4)

    @classmethod
    def to_sql_key(cls, value: str) -> str:
        """Express the same instant in UTC with canonical seconds and fractional digits."""
        year, stamp = cls.instant(value)
        return f"{cls.year_text(year)}-{stamp}Z"

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Require UTC text with explicit seconds and canonical fractional digits."""
        return [
            f"{c} NOT GLOB '-0000-*'",
            f"instr({c},'T')>0 AND substr({c},-1)='Z'",
            f"length({c})-instr({c},'T')>=9",
            f"(instr({c},'.')=0 OR substr({c},-2,1)<>'0')",
        ]

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Validate the date, clock, offset, and any UTC restriction on the column."""
        utc = has_constant_annotation(annotations, "Semantics.TimeZone", "String", "UTC")
        zulu = f"substr({c},-1) IN ('Z','z')"
        offset = f"substr({c},-6)"
        if utc:
            zone = f"{offset} IN ('+00:00','-00:00')"
        else:
            zone = f"({offset} GLOB '[+-][01][0-9]:[0-5][0-9]'" f" AND substr({offset},2)<='14:00')"
        t = f"instr(upper({c}),'T')"
        zone_length = f"CASE WHEN {zulu} THEN 1 ELSE 6 END"
        clock = f"substr({c},{t}+1,length({c})-{t}-({zone_length}))"
        return [
            f"{t}>0",
            *_calendar_checks(c, t),
            f"({zulu} OR {zone})",
            *_clock_checks(clock, cls.precision(facets)),
        ]


_XSD_DAY_TIME_DURATION = (
    r"(?P<sign>-?)P(?=[0-9]|T[0-9.])(?:(?P<days>[0-9]+)D)?"
    r"(?:T(?=[0-9.])(?:(?P<hours>[0-9]+)H)?(?:(?P<minutes>[0-9]+)M)?"
    r"(?:(?=[0-9]|\.[0-9])(?P<seconds>[0-9]*)(?:\.(?P<fraction>[0-9]*))?S)?)?"
)


def _interval_checks(c: str, body: str, precision: int | None) -> list[str]:
    """Validate ordered duration components after stripping the supported sign."""
    # Removing digits leaves one of a finite set of legal unit sequences.
    units = body
    for digit in "0123456789":
        units = f"replace({units},'{digit}','')"
    forms = ["'PD'"]
    for days in ("P", "PD"):
        for clock in ("H", "M", "S", "HM", "HS", "MS", "HMS"):
            forms.append(f"'{days}T{clock}'")
            if clock.endswith("S") and precision != 0:
                forms.append(f"'{days}T{clock[:-1]}.S'")
    dot = f"instr({c},'.')"
    checks = [
        f"instr({c},char(0))=0",
        f"{body} GLOB 'P*'",
        f"substr({body},-1) IN ('D','H','M','S')",
        f"{units} IN ({','.join(forms)})",
        f"{body} NOT GLOB '*[^0-9][DHMS.]*'",
        f"{body} NOT GLOB '*[0-9]T*'",
    ]
    if precision is not None:
        checks.append(f"({dot}=0 OR length({c})-{dot}-1 BETWEEN 1 AND {precision})")
    return checks


class _DayTimeInterval(Temporal):
    """Common elapsed-seconds identity for duration-form EDM values."""

    @classmethod
    def total_seconds(cls, value: str) -> DecimalNumber:
        """Return exact elapsed seconds independently of the active decimal context."""
        return cls._seconds_from_parts(cls._parse(value))

    @staticmethod
    def _seconds_from_parts(parts: Mapping[str, str | None]) -> DecimalNumber:
        # Decimal's integer conversion is exact even above Python's int-string digit limit.
        days, hours, minutes, seconds = (
            int(DecimalNumber(parts[k] or "0")) for k in ("days", "hours", "minutes", "seconds")
        )
        total = ((days * 24 + hours) * 60 + minutes) * 60 + seconds
        fraction = (parts["fraction"] or "").rstrip("0")
        sign = "-" if parts["sign"] == "-" and (total or fraction) else ""
        suffix = "." + fraction if fraction else ""
        return DecimalNumber(f"{sign}{DecimalNumber(total)}{suffix}")

    @classmethod
    def to_sql_key(cls, value: str) -> str:
        """Express the interval in elapsed seconds for equality and key comparisons."""
        seconds = cls.total_seconds(value)
        sign = "-" if seconds.is_signed() else ""
        return f"{sign}PT{seconds.copy_abs():f}S"

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Require elapsed-seconds notation and a single spelling of zero for keys."""
        return [
            f"({c} GLOB 'PT[0-9]*S' OR {c} GLOB '-PT[0-9]*S')",
            f"substr(ltrim({c},'-'),3,length(ltrim({c},'-'))-3) NOT GLOB '*[^0-9.]*'",
            f"ltrim({c},'-') NOT GLOB 'PT0[0-9]*'",
            f"{c} <> '-PT0S'",
            f"(instr({c},'.')=0 OR substr({c},-2,1)<>'0')",
        ]


class Duration(_DayTimeInterval):
    """Signed day-time interval, with up to twelve fractional second places."""

    pattern = (
        r"(?ai)(?P<sign>[+-]?)P(?=[0-9]|T[0-9])(?:(?P<days>[0-9]+)D)?"
        r"(?:T(?=[0-9])(?:(?P<hours>[0-9]+)H)?(?:(?P<minutes>[0-9]+)M)?"
        r"(?:(?P<seconds>[0-9]+)(?:\.(?P<fraction>[0-9]{1,12}))?S)?)?"
    )
    notes = (
        "Duration text preserves the supplied units. Use ODATA_DURATION to compare elapsed time.",
    )

    @classmethod
    def from_csdl_constant(cls, text: str) -> DecimalNumber:
        """Read the XML Schema dayTimeDuration expression, retaining exact fractional seconds."""
        match = re.fullmatch(_XSD_DAY_TIME_DURATION, text.strip(" \t\r\n"))
        if match is None:
            raise ValueError("expected an XML Schema dayTimeDuration")
        return cls._seconds_from_parts(match.groupdict())

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Check the duration components and the precision of fractional seconds."""
        precision = cls.precision(facets)
        body = f"upper(substr({c},1+(substr({c},1,1) IN ('+','-'))))"
        return _interval_checks(c, body, precision)


class Time(_DayTimeInterval):
    """Legacy OData duration-form time value."""

    pattern = _XSD_DAY_TIME_DURATION
    notes = (
        "Time text preserves the supplied units. Register temporal operations and use "
        "COLLATE ODATA_TIME to compare exact elapsed seconds.",
    )

    @classmethod
    def precision(cls, facets: Mapping[str, str]) -> int:
        """Bound a legacy nonnegative precision by the largest possible SQLite length."""
        if "Precision" not in facets:
            return Int64.maximum
        digits = _nonnegative_digits(facets["Precision"], "Precision")
        if len(digits) > len(str(Int64.maximum)):
            return Int64.maximum
        return min(int(digits), Int64.maximum)

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Require the same uppercase duration components accepted by the legacy time codec."""
        body = f"substr({c},1+(substr({c},1,1)='-'))"
        # XML Schema allows .5S and 1.S. Supply digits around the point for
        # the shared grammar check, then count fractional places in the original.
        checks = _interval_checks(c, f"replace({body},'.','0.0')", None)
        checks.append(f"{body} NOT GLOB '*[^0-9].S'")
        if "Precision" in facets:
            dot = f"instr({c},'.')"
            checks.append(f"({dot}=0 OR length({c})-{dot}-1 <= {cls.precision(facets)})")
        return checks

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Require a fractional digit after the point in canonical legacy keys."""
        return [*super().key_checks(c), f"{c} NOT GLOB '*.S'"]


type PointComponent = int | float | str


class Spatial[Value, Stored](PrimitiveType, ABC):
    """Spatial primitive with an SRID facet and a shape-specific SQLite codec."""

    shape: str
    default_srid: str
    csdl_facets = frozenset({"SRID"})

    shapes = (
        "POINT",
        "LINESTRING",
        "POLYGON",
        "MULTIPOINT",
        "MULTILINESTRING",
        "MULTIPOLYGON",
        "GEOMETRYCOLLECTION",
    )

    @classmethod
    def srid_facet(cls, facets: Mapping[str, str]) -> str:
        """Resolve the default, fixed, or variable spatial reference identifier."""
        srid = facets.get("SRID", cls.default_srid).strip(" \t\r\n")
        if srid == "variable":
            return srid
        return _nonnegative_digits(srid, f"{cls.edm_name} SRID facet")

    @classmethod
    @abstractmethod
    def to_sql(cls, value: Value, *, facets: Mapping[str, str] | None = None) -> Stored:
        """Encode the value for the columns generated from these property facets."""
        raise NotImplementedError("Select a concrete EDM spatial type")

    @classmethod
    @abstractmethod
    def from_sql(cls, value: Stored, *, facets: Mapping[str, str] | None = None) -> Value:
        """Decode a stored spatial value with its optional property facets."""
        raise NotImplementedError("Select a concrete EDM spatial type")

    @classmethod
    @abstractmethod
    def from_csdl_default(
        cls, text: str, srid: str, version: str | None = None
    ) -> str | dict[str, PointComponent | None]:
        """Decode a spatial literal into the default used by the concrete storage layout."""
        raise NotImplementedError("Select a concrete EDM spatial type")


class SpatialText(Spatial[str, str]):
    """Spatial shape stored in one column as SRID-prefixed well-known text."""

    sql_type = "TEXT"
    notes = (
        "Bind extended well-known text. SQLite preserves coordinates and SRID; topology and spatial operations require a spatial library.",
    )

    @classmethod
    def to_sql(cls, value: str, *, facets: Mapping[str, str] | None = None) -> str:
        """Check the EWKT header and outer form, preserving the supplied coordinate text."""
        value = String.to_sql(value)
        header, separator, body = value.partition(";")
        match = re.fullmatch(r"SRID=([0-9]+)", header, re.ASCII | re.IGNORECASE)
        if not separator or match is None or "\0" in value or ";" in body:
            raise ValueError(f"Invalid {cls.edm_name} EWKT header")
        if facets is not None:
            srid = cls.srid_facet(facets)
            if srid != "variable" and match[1].lstrip("0") != srid.lstrip("0"):
                raise ValueError(f"EWKT SRID disagrees with declared SRID {srid}")
        body = body.strip(" \t\r\n")
        if cls is Geography and body.isascii() and body.upper() == "FULLGLOBE":
            return value
        keyword, opening, rest = body.partition("(")
        if opening:
            if not rest.endswith(")"):
                raise ValueError(f"Unclosed {cls.edm_name} EWKT")
        else:
            if len(body) < 7 or body[-5:].upper() != "EMPTY" or body[-6] not in " \t\r\n":
                raise ValueError(f"Expected {cls.edm_name} coordinates or EMPTY")
            keyword = body[:-5]
        keyword = keyword.rstrip(" \t\r\n")
        shape = keyword.rstrip("zZmM").rstrip(" \t\r\n")
        qualifier = keyword[len(shape) :].lstrip(" \t\r\n")
        shapes = (cls.shape,) if cls.shape else cls.shapes
        if (
            not keyword.isascii()
            or shape.upper() not in shapes
            or qualifier.upper() not in ("", "Z", "M", "ZM")
        ):
            raise ValueError(f"Invalid {cls.edm_name} EWKT shape {keyword!r}")
        return value

    @classmethod
    def from_sql(cls, value: str, *, facets: Mapping[str, str] | None = None) -> str:
        """Read stored EWKT verbatim, checking the declared SRID when supplied."""
        return value if facets is None else cls.to_sql(value, facets=facets)

    @classmethod
    def from_csdl_default(cls, text: str, srid: str, version: str | None = None) -> str:
        """Decode an OData spatial literal into EWKT using the declared SRID and version."""
        number, geometry = split_srid(text, srid)
        wkt = SpatialLiteralReader(geometry, version, Double.from_literal).geometry(cls.shape)
        return f"SRID={number};{wkt}"

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Constrain the EWKT header to compatible geometry types and spatial references."""
        srid = cls.srid_facet(facets)
        separator = f"instr({c},';')"
        digits = f"substr({c},6,{separator}-6)"
        checks = [
            f"upper(substr({c},1,5))='SRID='",
            f"{separator}>=7",
            f"{digits} NOT GLOB '*[^0-9]*'",
            f"instr({c},char(0))=0",
            f"instr(substr({c},{separator}+1),';')=0",
        ]
        if srid != "variable":
            # Leading zeros do not change the SRID. Text comparison avoids integer overflow.
            checks.append(f"ltrim({digits},'0')='{srid.lstrip('0')}'")

        whitespace = "char(32,9,13,10)"
        # Extract only the short keyword from parenthesized values. Geometries
        # with many coordinates can be considerably larger than their headers.
        trimmed = f"rtrim({c},{whitespace})"
        opening = f"instr({c},'(')"
        end = f"CASE WHEN {opening}>0 THEN {opening} ELSE length({trimmed})-4 END"
        keyword = f"upper(trim(substr({c},{separator}+1,({end})-{separator}-1),{whitespace}))"
        shape = f"rtrim(rtrim({keyword},'ZM'),{whitespace})"
        dimension = f"ltrim(substr({keyword},length({shape})+1),{whitespace})"
        allowed = ", ".join(f"'{name}'" for name in ((cls.shape,) if cls.shape else cls.shapes))
        form = (
            f"CASE WHEN {opening}>0 THEN substr({trimmed},-1)=')' ELSE upper(substr({trimmed},-5))='EMPTY' "
            f"AND instr({whitespace},substr({trimmed},-6,1))>0 END"
        )
        valid = f"{shape} IN ({allowed}) AND {dimension} IN ('','Z','M','ZM') AND ({form})"
        if cls is Geography:
            globe = f"upper(trim(substr({c},{separator}+1),{whitespace}))='FULLGLOBE'"
            valid = f"CASE WHEN {opening}=0 AND {globe} THEN 1 ELSE ({valid}) END"
        checks.append(f"({valid})")
        return checks


class Point(Spatial[Mapping[str, PointComponent | None], dict[str, PointComponent]]):
    """Point coordinates occupy separate X, Y, optional Z and M columns."""

    notes = ("Bind X and Y, optional Z and M, and SRID for a variable reference system.",)
    sql_type = "coordinate columns"
    shape = "POINT"

    @classmethod
    def from_csdl_default(
        cls, text: str, srid: str, version: str | None = None
    ) -> dict[str, float | int | str | None]:
        """Read the SRID and ordered coordinates of an OData fullPointLiteral."""
        value_srid, geometry = split_srid(text, srid)
        match = re.fullmatch(r"Point(?:\(|%28)(.*?)(?:\)|%29)", geometry, re.IGNORECASE | re.ASCII)
        if match is None:
            raise ValueError("expected Point(X Y [Z [M]])")
        values = coordinates(match[1], version, Double.from_literal)
        point: dict[str, PointComponent] = dict(zip(("X", "Y", "Z", "M"), values))
        if srid == "variable":
            point["SRID"] = value_srid
        # Include absent optional axes so an explicitly supplied Z or M also
        # distinguishes a caller's point from a wholly omitted property.
        return {"Z": None, "M": None, **cls.to_sql(point)}

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Require a point layout so each coordinate gets its own typed column checks."""
        raise ValueError(f"{c}: {cls.edm_name} requires named coordinate columns")

    @classmethod
    def members(cls, prop: Mapping[str, str]) -> Iterator[Element]:
        """Yield coordinate declarations and an SRID column when the reference system varies."""
        for axis in ("X", "Y", "Z", "M"):
            yield Element(
                "Property",
                Name=axis,
                Type="Edm.Double",
                Nullable="false" if axis in ("X", "Y") else "true",
            )
        if cls.srid_facet(prop) == "variable":
            yield Element("Property", Name="SRID", Type="Edm.Int32", Nullable="false")

    @classmethod
    def _srid(cls, value: Mapping[str, PointComponent | None], declared: str | None) -> int | None:
        """Resolve the point's SRID from its column or its fixed property facet."""
        # A fixed SRID lives in metadata and has no SQLite integer column.
        fixed = int(DecimalNumber(declared)) if declared not in (None, "variable") else None
        if "SRID" not in value:
            if declared == "variable":
                raise ValueError("A variable point requires an SRID")
            return fixed
        supplied = value["SRID"]
        if not isinstance(supplied, (str, int)) or isinstance(supplied, bool):
            raise TypeError("Expected an integer point SRID")
        if fixed is not None:
            matches = (
                cls.srid_facet({"SRID": supplied}) == declared
                if isinstance(supplied, str)
                else supplied == fixed
            )
            if not matches:
                raise ValueError(f"Point SRID disagrees with declared SRID {declared}")
            return fixed
        srid = Int32.to_sql(supplied)
        if srid < 0:
            raise ValueError("Point SRID must be non-negative")
        return srid

    @classmethod
    def to_sql(
        cls, value: Mapping[str, PointComponent | None], *, facets: Mapping[str, str] | None = None
    ) -> dict[str, PointComponent]:
        """Encode axes and, when a layout is supplied, bind its variable SRID column."""
        result: dict[str, PointComponent] = {}
        for axis in ("X", "Y", "Z", "M"):
            if axis in ("X", "Y"):
                ordinate = value[axis]
                if ordinate is None:
                    raise TypeError(f"Point {axis} requires a coordinate")
            else:
                ordinate = value.get(axis)
                if ordinate is None:
                    continue
            result[axis] = Double.to_sql(ordinate)
        declared = cls.srid_facet(facets) if facets is not None else None
        srid = cls._srid(value, declared)
        if srid is not None and declared in (None, "variable"):
            result["SRID"] = srid
        return result

    @classmethod
    def from_sql(
        cls, value: Mapping[str, PointComponent | None], *, facets: Mapping[str, str] | None = None
    ) -> dict[str, int | float]:
        """Decode coordinate columns and restore a fixed SRID from the supplied facets."""
        result = {k: Double.from_sql(v) for k, v in value.items() if k != "SRID" and v is not None}
        if facets is not None:
            if "X" not in result or "Y" not in result:
                raise ValueError("A present point requires X and Y coordinate columns")
            srid = cls._srid(value, cls.srid_facet(facets))
            if srid is not None:
                result["SRID"] = srid
        elif (stored := value.get("SRID")) is not None:
            result["SRID"] = int(stored)
        return result


class Byte(Integer):
    """Unsigned 8-bit integer."""

    minimum = 0
    maximum = 255


class SByte(Integer):
    """Signed 8-bit integer."""

    minimum = -128
    maximum = 127


class Int16(Integer):
    """Signed 16-bit integer."""

    minimum = -32768
    maximum = 32767


class Int32(Integer):
    """Signed 32-bit integer."""

    minimum = -2147483648
    maximum = 2147483647


class Int64(Integer):
    """Signed 64-bit integer."""

    minimum = -9223372036854775808
    maximum = 9223372036854775807


class Guid(PrimitiveType):
    """128-bit identifier stored as lowercase hexadecimal in OData's 8-4-4-4-12 form."""

    sql_type = "TEXT"
    groups = (8, 4, 4, 4, 12)

    @staticmethod
    def parse(val: str) -> uuid.UUID | None:
        """Return the parsed UUID, or None when the input cannot be parsed."""
        try:
            return uuid.UUID(val)
        except (ValueError, TypeError, AttributeError):
            return None

    @classmethod
    def from_literal(cls, text: str) -> uuid.UUID:
        """Decode OData guidValue. Python's UUID constructor also accepts other spellings."""
        parsed = (
            cls.parse(text)
            if isinstance(text, str) and len(text) == 36 and text.isascii()
            else None
        )
        if parsed is None or str(parsed) != text.lower():
            raise ValueError("Expected an OData GUID in 8-4-4-4-12 hexadecimal form")
        return parsed

    @classmethod
    def to_sql(cls, value: uuid.UUID | str) -> str:
        """Encode a UUID as lowercase, hyphenated SQLite text."""
        return str(value if isinstance(value, uuid.UUID) else uuid.UUID(str(value)))

    @classmethod
    def from_sql(cls, value: str) -> uuid.UUID:
        """Restore a Python UUID from its SQLite text representation."""
        return uuid.UUID(value)

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Require lowercase hexadecimal digits in the five canonical UUID groups."""
        pattern = "-".join("[0-9a-f]" * width for width in cls.groups)
        # GLOB stops at U+0000, while the primary key compares the whole text.
        return [f"instr({c},char(0))=0", f"{c} GLOB '{pattern}'"]


class Decimal(PrimitiveType):
    """Numeric values with decimal representation."""

    csdl_facets = frozenset({"Precision", "Scale"})
    sql_type = "TEXT"
    notes = (
        "Bind base-ten text from odatasql.edm.Decimal.to_sql() to preserve every digit. "
        "SQLite text ordering is lexical. For numeric ordering, call "
        "odatasql.sqlite.decimals.register_decimal_operations(connection) and use COLLATE ODATA_DECIMAL.",
    )

    @classmethod
    def to_sql(cls, value: DecimalNumber | int | str) -> str:
        """Preserve finite decimal digits as fixed-point text and encode special values."""
        if isinstance(value, float):
            raise TypeError("Use decimal text or Decimal to avoid binary rounding")
        if isinstance(value, bool) or not isinstance(value, (DecimalNumber, int, str)):
            raise TypeError("Expected a Decimal, integer, or decimal text")
        number = cls.from_sql(value) if isinstance(value, str) else DecimalNumber(value)
        if number.is_nan():
            return "NaN"
        if number.is_infinite():
            return "-INF" if number.is_signed() else "INF"
        return format(number, "f")

    @classmethod
    def from_literal(cls, text: str, *, version: str | None = "4.01") -> DecimalNumber:
        """Parse decimal text using the numeric grammar of the declaring OData version."""
        return cls.from_sql(_real_literal(text, extended=version != "4.0"))

    @classmethod
    def to_sql_key(cls, value: DecimalNumber | int | str) -> str:
        """Encode equal decimal values identically without context rounding."""
        text = cls.to_sql(value)
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text == "-0" else text

    @classmethod
    def key_checks(cls, c: str) -> list[str]:
        """Exclude redundant zeros and negative zero from decimal keys."""
        return [
            f"{c} <> '-0'",
            f"ltrim({c},'-') NOT GLOB '0[0-9]*'",
            f"(instr({c},'.') = 0 OR substr({c},-1) <> '0')",
        ]

    @classmethod
    def from_sql(cls, value: str) -> DecimalNumber:
        """Restore a Python Decimal directly from the stored text."""
        if not isinstance(value, str):
            raise TypeError("Expected SQLite decimal text")
        # The constructor keeps all digits. Its context controls malformed-input handling.
        try:
            return DecimalNumber(value, context=Context(traps=[InvalidOperation]))
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal text") from exc

    @classmethod
    def checks(cls, c: str, facets: Mapping[str, str], annotations: Iterable[Element]) -> list[str]:
        """Build SQL predicates for decimal syntax, precision, and scale."""
        checks = []
        unsigned = f"ltrim({c},'-')"
        checks.extend([f"{c} NOT GLOB '--*'", f"instr({c},char(0))=0"])
        digits = f"replace({unsigned},'.','')"
        checks.extend(
            [
                f"length({digits}) > 0",
                f"{digits} NOT GLOB '*[^0-9]*'",
                f"instr({unsigned},'.') != 1",
                f"substr({unsigned},-1) != '.'",
                f"length({unsigned}) - length({digits}) <= 1",
            ]
        )
        precision, scale = cls.precision_scale(facets)
        whole = f"length(ltrim(substr({unsigned},1,instr({unsigned}||'.','.')-1),'0'))"
        if scale == "floating":
            if precision is not None and precision <= Int64.maximum:
                checks.append(f"length(trim({digits},'0')) <= {precision}")
                # IEEE decimal interchange formats bound both the leading place
                # and the smallest nonzero place, including subnormal values.
                bounds = {7: (96, -101), 16: (384, -398), 34: (6144, -6176)}
                if precision in bounds:
                    emax, etiny = bounds[precision]
                    fraction = f"substr({unsigned},instr({unsigned}||'.','.')+1)"
                    checks.extend(
                        [f"{whole} <= {emax + 1}", f"length(rtrim({fraction},'0')) <= {-etiny}"]
                    )
            return [f"({c} IN ('NaN','-INF','INF') OR (" + " AND ".join(checks) + "))"]
        frac = f"(CASE WHEN instr({unsigned},'.')=0 THEN 0 ELSE length({unsigned})-instr({unsigned},'.') END)"
        if isinstance(scale, int) and scale <= Int64.maximum:
            checks.append(f"{frac} <= {scale}")
        if precision is not None:
            if precision <= Int64.maximum:
                checks.append(f"{whole} + {frac} <= {precision}")
            # Two large facets can still leave only a few integral digits.
            if isinstance(scale, int) and precision - scale <= Int64.maximum:
                checks.append(f"{whole} <= {precision - scale}")
        return checks

    @classmethod
    def precision_scale(cls, facets: Mapping[str, str]) -> tuple[int | None, int | str | None]:
        """Resolve and validate the declared decimal domain before rendering SQLite checks."""
        raw_scale = facets.get("Scale")
        scale: str | int | None = None
        if raw_scale is not None:
            scale = raw_scale.strip().lower()
            if scale not in ("variable", "floating"):
                scale = int(DecimalNumber(_nonnegative_digits(scale, "decimal Scale")))
        raw_precision = facets.get("Precision")
        precision = None
        if raw_precision is not None:
            precision = int(DecimalNumber(_nonnegative_digits(raw_precision, "decimal Precision")))
            if precision == 0:
                raise ValueError("Decimal Precision must be positive")
            if isinstance(scale, int) and scale > precision:
                raise ValueError("Decimal Scale exceeds Precision")
        return precision, scale


class Geography(SpatialText):
    """Any geometry in a geographic coordinate system."""

    default_srid = "4326"
    shape = ""


class GeographyPoint(Point):
    """Point in a geographic coordinate system."""

    default_srid = "4326"
    shape = "POINT"


class GeographyLineString(SpatialText):
    """LineString in a geographic coordinate system."""

    default_srid = "4326"
    shape = "LINESTRING"


class GeographyPolygon(SpatialText):
    """Polygon in a geographic coordinate system."""

    default_srid = "4326"
    shape = "POLYGON"


class GeographyMultiPoint(SpatialText):
    """MultiPoint in a geographic coordinate system."""

    default_srid = "4326"
    shape = "MULTIPOINT"


class GeographyMultiLineString(SpatialText):
    """MultiLineString in a geographic coordinate system."""

    default_srid = "4326"
    shape = "MULTILINESTRING"


class GeographyMultiPolygon(SpatialText):
    """MultiPolygon in a geographic coordinate system."""

    default_srid = "4326"
    shape = "MULTIPOLYGON"


class GeographyCollection(SpatialText):
    """Collection in a geographic coordinate system."""

    default_srid = "4326"
    shape = "GEOMETRYCOLLECTION"


class Geometry(SpatialText):
    """Any geometry in a planar coordinate system."""

    default_srid = "0"
    shape = ""


class GeometryPoint(Point):
    """Point in a planar coordinate system."""

    default_srid = "0"
    shape = "POINT"


class GeometryLineString(SpatialText):
    """LineString in a planar coordinate system."""

    default_srid = "0"
    shape = "LINESTRING"


class GeometryPolygon(SpatialText):
    """Polygon in a planar coordinate system."""

    default_srid = "0"
    shape = "POLYGON"


class GeometryMultiPoint(SpatialText):
    """MultiPoint in a planar coordinate system."""

    default_srid = "0"
    shape = "MULTIPOINT"


class GeometryMultiLineString(SpatialText):
    """MultiLineString in a planar coordinate system."""

    default_srid = "0"
    shape = "MULTILINESTRING"


class GeometryMultiPolygon(SpatialText):
    """MultiPolygon in a planar coordinate system."""

    default_srid = "0"
    shape = "MULTIPOLYGON"


class GeometryCollection(SpatialText):
    """Collection in a planar coordinate system."""

    default_srid = "0"
    shape = "GEOMETRYCOLLECTION"


# CSDL 4.x key properties may use these types directly or via a type definition.
KEY_PRIMITIVES = frozenset(
    (
        Boolean,
        Byte,
        Date,
        DateTimeOffset,
        Decimal,
        Duration,
        Guid,
        Int16,
        Int32,
        Int64,
        SByte,
        String,
        TimeOfDay,
    )
)


# Concrete descriptors, including the two spatial families and legacy temporal names.
PRIMITIVES: dict[str, type[PrimitiveType]] = {
    descriptor.edm_name: descriptor
    for descriptor in (
        Binary,
        Boolean,
        Byte,
        Date,
        DateTimeOffset,
        Decimal,
        Double,
        Duration,
        Int16,
        Int32,
        Int64,
        SByte,
        Single,
        Stream,
        String,
        TimeOfDay,
        Guid,
        Geography,
        GeographyPoint,
        GeographyLineString,
        GeographyPolygon,
        GeographyMultiPoint,
        GeographyMultiLineString,
        GeographyMultiPolygon,
        GeographyCollection,
        Geometry,
        GeometryPoint,
        GeometryLineString,
        GeometryPolygon,
        GeometryMultiPoint,
        GeometryMultiLineString,
        GeometryMultiPolygon,
        GeometryCollection,
        DateTime,
        Time,
    )
}
