"""Require complete joined rows for abstract EDM types at transaction commit."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.sqlite.storage.columns import literal, names, property_type, q, reference_property

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


def require_subtype(parent: Table, target: str, target_keys: Iterable[str]) -> None:
    """Require the selected subtype row to exist by the end of the transaction."""
    parent_keys = names(parent.column_names[key] for key in parent.key)
    parent.constraints.append(
        f"FOREIGN KEY ({parent_keys}) REFERENCES {q(target)} ({names(target_keys)}) "
        "DEFERRABLE INITIALLY DEFERRED"
    )


def require_concrete_instance(
    model: Model, parent: Table, children: Sequence[Table], identifiers: SqlNames
) -> list[Table]:
    """Require each abstract row to have a subtype and return any membership tables needed."""
    if not children:
        parent.constraints.append("CHECK (0)")
        return []
    if len(children) == 1:
        (child,) = children
        require_subtype(parent, child.name, [child.column_names[k] for k in parent.key])
        return []

    # Keep wide subtype families below SQLite's column limit. Each intermediate
    # table represents membership in one group, using the same parent identity.
    key_names = [parent.column_names[k] for k in parent.key]
    members = [(child, [child.column_names[k] for k in parent.key]) for child in children]
    tables = []
    group_size = 128
    while len(members) > 1:
        groups = []
        for start in range(0, len(members), group_size):
            group = members[start : start + group_size]
            if len(group) == 1:
                groups.extend(group)
                continue
            table = membership_table(model, parent, key_names, group, identifiers)
            tables.append(table)
            groups.append((table, key_names))
        members = groups
    target, columns = members[0]
    require_subtype(parent, target.name, columns)
    return tables


def membership_table(
    model: Model,
    parent: Table,
    key_names: list[str],
    members: list[tuple[Table, list[str]]],
    identifiers: SqlNames,
) -> Table:
    """Build a table whose discriminator selects the foreign key to one subtype branch."""
    # A foreign key cannot target a UNION. Store the selected branch and
    # make each selection reference an actual row in that branch's table.
    props = {
        name: reference_property(prop)
        for name, prop in zip(key_names, parent.key.values(), strict=True)
    }
    membership = type(parent)(identifiers.claim("@concrete/" + parent.name), props, props.copy())
    membership.props["@type"] = Element(
        "Property", Name="@type", Type="Edm.String", Nullable="false"
    )
    membership.required.update(membership.props)
    membership.column_names = {name: name for name in membership.props}
    tag = q("@type")
    membership.constraints.append(
        f"CHECK ({tag} IN ({', '.join(literal(c.name) for c, _ in members)}))"
    )

    key_property = next(iter(parent.key.values()))
    key_type, _, _ = property_type(model, key_property)
    if key_type is None:
        raise ValueError(f"{parent.name}: unsupported key type {key_property.attrib['Type']}")
    for index, (child, child_keys) in enumerate(members):
        branch = f"@branch/{index}"
        # One NULL component disables a composite FK for all unselected branches.
        membership.comparison_columns[branch] = (
            f"{q(branch)} {key_type.sql_type} AS (CASE WHEN {tag} = {literal(child.name)} THEN {q(key_names[0])} END) VIRTUAL"
        )
        membership.constraints.append(
            f"FOREIGN KEY ({names([branch, *key_names[1:]])}) "
            f"REFERENCES {q(child.name)} ({names(child_keys)}) ON DELETE CASCADE"
        )
        put = (
            f"INSERT INTO {q(membership.name)} ({names([*key_names, '@type'])}) VALUES "
            f"({', '.join('NEW.' + q(k) for k in child_keys)}, {literal(child.name)});"
        )
        insert = q("@concrete/insert/" + child.name)
        child.triggers.append(
            f"CREATE TRIGGER {insert} AFTER INSERT ON {q(child.name)} BEGIN {put} END;"
        )
        changed = " OR ".join(f"OLD.{q(k)} IS NOT NEW.{q(k)}" for k in child_keys)
        old = " AND ".join(
            f"{q(pk)} = OLD.{q(ck)}" for pk, ck in zip(key_names, child_keys, strict=True)
        )
        update = q("@concrete/update/" + child.name)
        child.triggers.append(
            f"CREATE TRIGGER {update} AFTER UPDATE OF {names(child_keys)} ON {q(child.name)} "
            f"WHEN {changed} BEGIN DELETE FROM {q(membership.name)} WHERE {old} "
            f"AND {tag} = {literal(child.name)}; {put} END;"
        )
    return membership
