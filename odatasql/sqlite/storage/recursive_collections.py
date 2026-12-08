"""Use one typed collection table for every depth of a self-recursive collection."""

from __future__ import annotations

from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.sqlite.storage.columns import literal, names, q

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table


def add_node_identity(table: Table) -> None:
    # A node ID is local to the owning collection. Assign increasing IDs along
    # each branch so cycles are impossible even when foreign keys are deferred.
    """Add owner-scoped node, parent, and member discriminators for recursive items."""
    for name, edm, default in (
        ("@node", "Int64", None),
        ("@parent", "Int64", "0"),
        ("@member", "String", ""),
    ):
        prop = Element("Property", Name=name, Type=f"Edm.{edm}", Nullable="false")
        if default is not None:
            prop.set("DefaultValue", default)
        table.props[name] = prop
    table.key["@node"] = table.props["@node"]
    table.constraints.append('CHECK ("@parent" >= 0 AND "@parent" < "@node")')


def constrain_nodes(
    table: Table, owner: list[str], members: dict[str, bool | None], root_nullable: bool | None
) -> dict:
    """Check parent membership, sibling positions, and each branch's item nullability."""
    branches = {"": root_nullable, **members}
    members_sql = ", ".join(map(literal, members))
    table.constraints.append(
        f"""CHECK (("@parent" = 0 AND "@member" = '') OR ("@parent" > 0 AND "@member" IN ({members_sql})))"""
    )
    table.constraints.append(f"UNIQUE ({names([*owner, '@parent', '@member', 'ordinal'])})")
    table.comparison_columns["@ancestor"] = '"@ancestor" INTEGER AS (nullif("@parent", 0)) VIRTUAL'
    presence = table.column_names.get("value/@present")
    target = "@node"
    if presence:
        # Only a present item can own nodes. A null item can still occupy a slot.
        target = "@parentable"
        table.comparison_columns[target] = (
            f'{q(target)} INTEGER AS (CASE WHEN {q(presence)} THEN "@node" END) VIRTUAL'
        )
        table.constraints.append(f"UNIQUE ({names([*owner, target])})")
        required = ", ".join(
            literal(name) for name, nullable in branches.items() if nullable is False
        )
        if required:
            table.constraints.append(f'CHECK ("@member" NOT IN ({required}) OR {q(presence)} = 1)')
    table.constraints.append(
        f"FOREIGN KEY ({names([*owner, '@ancestor'])}) REFERENCES "
        f"{q(table.name)} ({names([*owner, target])}) ON DELETE CASCADE"
    )
    return {
        "node_column": "@node",
        "parent_column": "@parent",
        "member_column": "@member",
        "root_parent": 0,
        "root_member": "",
        "root_nullable_items": root_nullable,
        "members": {name: {"nullable_items": nullable} for name, nullable in members.items()},
    }
