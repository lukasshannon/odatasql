"""Expose declared enumeration members as read-only SQLite relations."""

from __future__ import annotations

from odatasql.csdl import EnumType
from odatasql.sqlite.storage.columns import literal, q
from odatasql.sqlite.storage.identifiers import SqlNames


def enumeration_views(enums: dict[str, EnumType], identifiers: SqlNames) -> tuple[dict, list[str]]:
    """Emit a queryable label-to-value view and its mapping for each named enumeration."""
    ddl = []
    mapping = {}
    for name, enum in enums.items():
        view = identifiers.claim("@enum/" + name)
        members = enum.member_values
        seen = set()
        rows = []
        for ordinal, (label, number) in enumerate(members.items()):
            canonical = int(number not in seen)
            rows.append(f"({ordinal}, {literal(label)}, {number}, {canonical})")
            seen.add(number)
        # VALUES has no compound-SELECT term limit. Legacy documents can also
        # declare an empty enumeration, which still has a queryable schema.
        body = "VALUES\n    " + ",\n    ".join(rows) if rows else "SELECT 0, '', 0, 0 WHERE 0"
        ddl.append(f"CREATE VIEW {q(view)} (ordinal, name, value, is_canonical) AS\n{body};")
        mapping[name] = {
            "underlying_type": enum.underlying_type.edm_name,
            "is_flags": enum.is_flags,
            "members": members,
            "columns": [],
            "view": view,
        }
    return mapping, ddl
