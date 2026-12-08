"""Apply a navigation's delete rule only when its declaring subtype is present."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from odatasql.sqlite.navigation.relationships import dependent_reset_values, reset_statements
from odatasql.sqlite.storage.columns import literal, names, q, reference_property
from odatasql.sqlite.storage.joined_keys import joined_identities, participating_tables

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model, Relation
    from odatasql.sqlite.storage.identifiers import SqlNames


def _old_identity(table: Table, labels: Sequence[str], alias: str) -> str:
    """Match a projected storage key against the row that fired a delete trigger."""
    return " AND ".join(
        f"{alias}.{q(label)} = OLD.{q(table.column_names[key])}"
        for key, label in zip(table.key, labels, strict=True)
    )


def _surviving_dependents(lineage: Sequence[Table], deleted: Table) -> str:
    """Exclude the FK holder that vanishes through the same inheritance cascade."""
    if not any(ancestor is deleted for ancestor in lineage):
        return ""
    dependent = lineage[0]
    key = names(dependent.column_names[field] for field in dependent.key)
    if dependent.key.keys() == deleted.key.keys():
        old_key = ", ".join("OLD." + q(deleted.column_names[field]) for field in dependent.key)
        return f" AND ({key}) <> (SELECT {old_key})"

    # A keyed descendant of a keyless row may store only its natural key.
    # Translate OLD through the table that carries both keys before deleting it.
    query, labels = joined_identities(participating_tables(lineage, [deleted]))
    match = _old_identity(deleted, labels[deleted.name], "dying")
    target = names(labels[dependent.name])
    return f" AND ({key}) NOT IN (SELECT {target} FROM ({query}) AS dying WHERE {match})"


def _live_target_join(entry: dict, path: str, tables: dict[str, Table]) -> str:
    """Follow a bridge to the opposite entity, which an inverse cascade may have deleted."""
    source_role = entry["navigation_sources"][path]
    target_role = "dependent" if source_role == "principal" else "principal"
    pairs = entry["link_columns"][target_role]
    match = " AND ".join(f"e.{q(child)} = t.{q(parent)}" for child, parent in pairs)
    return f" JOIN {q(tables[entry[target_role]].name)} AS t ON {match}"


def _cascade_snapshot(
    table: Table,
    target: Table,
    root: Table,
    edge: Table,
    path: str,
    source_filter: str,
    target_pairs: Sequence[tuple[str, str]],
    target_query: str,
    labels: dict[str, list[str]],
    bridge: bool,
    identifiers: SqlNames,
) -> Table:
    """Capture related root keys before inheritance or an inverse action removes the links."""
    prefix = "@subtype-cascade/" + path + "/" + table.name
    work = type(table)(identifiers.claim(prefix), {}, {})

    def snapshot_columns(prefix: str, owner: Table) -> list[str]:
        columns = []
        for field, prop in owner.key.items():
            column = prefix + "/" + owner.column_names[field]
            work.props[column] = work.key[column] = reference_property(prop)
            columns.append(column)
        return columns

    source_columns = snapshot_columns("source", table)
    root_columns = snapshot_columns("root", root)
    selected = ["OLD." + q(table.column_names[k]) for k in table.key]
    old_key = ", ".join(selected)
    batch = f"({names(source_columns)}) = (SELECT {old_key})"
    clear = f"DELETE FROM {q(work.name)} WHERE {batch};"
    selected.extend("t." + q(label) for label in labels[root.name])
    target_columns = root_columns
    if bridge and root is not target:
        target_columns = snapshot_columns("target", target)
        selected.extend("t." + q(label) for label in labels[target.name])
    by_target = dict((parent, child) for child, parent in target_pairs)
    edge_keys = [by_target[target.column_names[k]] for k in target.key]
    join = " AND ".join(
        f"e.{q(child)} = t.{q(label)}"
        for child, label in zip(edge_keys, labels[target.name], strict=True)
    )
    capture = (
        f"INSERT INTO {q(work.name)} ({names(work.key)}) SELECT {', '.join(selected)} "
        f"FROM {q(edge.name)} AS e JOIN ({target_query}) AS t ON {join} WHERE {source_filter};"
    )
    roots = names(root.column_names[k] for k in root.key)
    delete = f"DELETE FROM {q(root.name)} WHERE ({roots}) IN (SELECT {names(root_columns)} FROM {q(work.name)} WHERE {batch});"
    if bridge:
        delete += f"\n    DELETE FROM {q(edge.name)} WHERE ({names(edge_keys)}) IN (SELECT {names(target_columns)} FROM {q(work.name)} WHERE {batch});"
    for event, statements in (("BEFORE", [clear, capture]), ("AFTER", [delete, clear])):
        trigger = identifiers.claim(prefix + "/" + event.lower())
        body = "\n    ".join(statements)
        table.add_delete_trigger(
            f"CREATE TRIGGER {q(trigger)} {event} DELETE ON {q(table.name)} BEGIN\n    {body}\nEND;"
        )
    return work


def install_subtype_delete(
    model: Model,
    relation: Relation,
    path: str,
    entry: dict,
    lineage: Sequence[Table],
    endpoint: Table,
    edge: Table,
    columns: Sequence[tuple[str, str]],
    tables: dict[str, Table],
    identifiers: SqlNames,
) -> list[Table]:
    """Apply the declared action when a deletion removes a member of this subtype.

    The scope view translates the declaring subtype's identity to the relationship's
    physical endpoint key. A BEFORE trigger on each inheritance table can still see
    that membership when a caller deletes either the subtype or one of its ancestors.
    """
    prefix = "@subtype-delete/" + path
    scope = identifiers.claim(prefix + "/scope")
    chain = participating_tables(lineage, [endpoint, lineage[-1]])
    query, labels = joined_identities(chain)
    lineage[0].views.append(f"CREATE VIEW {q(scope)} AS {query};")
    identity = {tuple(table.key): labels[table.name] for table in chain}
    by_column = dict(
        zip((endpoint.column_names[k] for k in endpoint.key), labels[endpoint.name], strict=True)
    )
    projected = names(by_column[target] for _, target in columns)
    edge_fields = names(source for source, _ in columns)
    action = relation.subtype_delete_actions[path]
    bridge = "link_table" in entry
    target_join = ""
    defaults: dict[str, str | None] = {}
    required: list[str] = []
    dependent_lineage: list[Table] = []
    snapshots: list[Table] = []
    if action == "Cascade":
        role = entry["navigation_sources"][path]
        other = "dependent" if role == "principal" else "principal"
        target_lineage = [tables[name] for name in reversed(tuple(model.lineage(entry[other])))]
        target, root = target_lineage[0], target_lineage[-1]
        target_query, target_labels = joined_identities(
            participating_tables(target_lineage, [root])
        )
        target_pairs = (
            entry["link_columns"][other]
            if bridge
            else [(target.column_names[k], target.column_names[k]) for k in target.key]
        )
    elif bridge and action == "None":
        target_join = _live_target_join(entry, path, tables)
    elif not bridge and action != "None":
        dependent_lineage = [
            tables[name] for name in reversed(tuple(model.lineage(entry["dependent"])))
        ]
        keys = entry["columns"]
        extra = [pair for pair in relation.equalities() if pair not in keys]
        defaults, required, _ = dependent_reset_values(
            model,
            edge,
            keys,
            extra,
            entry.get("shared_dependent_properties", ()),
            action == "SetDefault",
        )

    for table in lineage:
        match = _old_identity(table, identity[tuple(table.key)], "s")
        selected = f"(SELECT {projected} FROM {q(scope)} AS s WHERE {match})"
        where = f"({edge_fields}) = {selected}"
        if action == "Cascade":
            qualified = ", ".join(f"e.{q(child)}" for child, _ in columns)
            snapshots.append(
                _cascade_snapshot(
                    table,
                    target,
                    root,
                    edge,
                    path,
                    f"({qualified}) = {selected}",
                    target_pairs,
                    target_query,
                    target_labels,
                    bridge,
                    identifiers,
                )
            )
            continue
        if action == "None":
            qualified = ", ".join(f"e.{q(child)}" for child, _ in columns)
            exists = (
                f"SELECT 1 FROM {q(edge.name)} AS e{target_join} WHERE ({qualified}) = {selected}"
            )
            commands = [
                f"SELECT RAISE(ABORT, {literal(path + ': cannot delete with related entities')}) WHERE EXISTS ({exists});"
            ]
        elif bridge:
            commands = [f"DELETE FROM {q(edge.name)} WHERE {where};"]
        else:
            where += _surviving_dependents(dependent_lineage, table)
            commands = reset_statements(edge, defaults, required, where, path)
        if commands:
            trigger = identifiers.claim(prefix + "/" + table.name)
            body = "\n    ".join(commands)
            table.add_delete_trigger(
                f"CREATE TRIGGER {q(trigger)} BEFORE DELETE ON {q(table.name)} BEGIN\n    {body}\nEND;"
            )
    entry.setdefault("subtype_delete_actions", {})[path] = str(action)
    return snapshots
