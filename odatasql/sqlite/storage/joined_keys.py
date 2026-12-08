"""Join inherited storage identities and enforce alternate keys across entity tables."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

from odatasql.sqlite.storage.columns import literal, names, q
from odatasql.sqlite.storage.identifiers import SqlNames
from odatasql.sqlite.storage.resources import SET_COLUMN

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table


def participating_tables(lineage: Sequence[Table], owners: Iterable[Table]) -> list[Table]:
    """Select the lineage tables needed to reach the owners and translate their keys."""
    # All types below a key declaration share its identity. Only the declaring
    # subtype can translate an OData key to a keyless ancestor's local identity.
    participating = {lineage[0].name, *(table.name for table in owners)}
    highest = max(i for i, table in enumerate(lineage) if table.name in participating)
    for child, parent in zip(lineage[:highest], lineage[1 : highest + 1]):
        if child.key.keys() != parent.key.keys():
            participating.add(child.name)
    return [table for table in lineage if table.name in participating]


def joined_select(
    chain: Sequence[Table], projection: dict[str, dict[str, str]], origin: str | None
) -> str:
    """Materialize wide joins in groups below SQLite's 64-table limit."""
    # A later group reads the previous result as one additional table.
    size = 64 if len(chain) <= 64 else 63
    ctes = []
    carry: dict[str, str] = {}
    for start in range(0, len(chain), size):
        stop = min(start + size, len(chain))
        select = [
            f"{expr} AS {q(label)}"
            for table in chain[start:stop]
            for label, expr in projection[table.name].items()
        ]
        first = chain[start]
        if start:
            previous = q(f"@batch/{start - size}")
            select.insert(0, f"{previous}.*")
            on = " AND ".join(
                f"{previous}.{q(carry[k])} = t{start}.{q(first.column_names[k])}" for k in first.key
            )
            joins = [f"FROM {previous} JOIN {q(first.name)} AS t{start} ON {on}"]
        else:
            joins = [f"FROM {q(first.name)} AS t0"]
        for i in range(start + 1, stop):
            child, parent = chain[i - 1], chain[i]
            on = " AND ".join(
                f"t{i-1}.{q(child.column_names[k])} = t{i}.{q(parent.column_names[k])}"
                for k in parent.key
            )
            joins.append(f"JOIN {q(parent.name)} AS t{i} ON {on}")
        if stop < len(chain):
            carry = {k: f"@join/{stop}/{j}" for j, k in enumerate(chain[stop].key)}
            child = chain[stop - 1]
            select.extend(
                f"t{stop-1}.{q(child.column_names[k])} AS {q(label)}" for k, label in carry.items()
            )
        if not start and origin is not None:
            joins.append(f"WHERE t0.{q(SET_COLUMN)} = {literal(origin)}")
        query = "SELECT " + ", ".join(select) + "\n" + "\n".join(joins)
        if size >= len(chain):
            return query
        batch = q(f"@batch/{start}")
        # SQLite 3.38 can flatten a materialized CTE inside a view used by a
        # trigger. OFFSET prevents flattening without changing which rows qualify.
        ctes.append(f"{batch} AS MATERIALIZED ({query} LIMIT -1 OFFSET 0)")
    visible = names(label for fields in projection.values() for label in fields)
    return "WITH " + ",\n".join(ctes) + f"\nSELECT {visible} FROM {batch}"


def joined_identities(chain: Sequence[Table]) -> tuple[str, dict[str, list[str]]]:
    """Project each participating table's full identity through the joined inheritance chain."""
    projection: dict[str, dict[str, str]] = {}
    labels: dict[str, list[str]] = {}
    for i, table in enumerate(chain):
        fields = {f"k{i}_{j}": f"t{i}.{q(table.column_names[k])}" for j, k in enumerate(table.key)}
        projection[table.name] = fields
        labels[table.name] = list(fields)
    return joined_select(chain, projection, None), labels


def install_joined_key(
    lineage: Sequence[Table],
    owners: dict[str, Table],
    mapping: dict,
    origin: str | None,
    identifiers: SqlNames,
) -> list[str]:
    """Expose complete tuples in a view and check the affected entity on each write."""
    chain = participating_tables(lineage, owners.values())
    leaf = chain[0]
    view = identifiers.claim("@alternate/" + mapping["target"])
    aliases = {table.name: f"t{i}" for i, table in enumerate(chain)}

    def field(table: Table, path: str) -> str:
        return aliases[table.name] + "." + q(table.column_names[path])

    projection: dict[str, dict[str, str]] = {table.name: {} for table in chain}
    # SQLite identifiers fold ASCII case. OData paths differing only in case
    # still need two independently addressable columns in the lookup view.
    view_names = SqlNames()
    columns = {path: view_names.claim(path) for path in owners}
    for path, owner in owners.items():
        projection[owner.name][columns[path]] = field(owner, path)
    projection[leaf.name][SET_COLUMN] = field(leaf, SET_COLUMN)
    identities = {}
    for table in chain:
        # Joined columns of the same storage identity have equal values.
        signature = tuple(table.key)
        if signature not in identities:
            identity = {k: view_names.claim(f"@row/{aliases[table.name]}/{k}") for k in table.key}
            identities[signature] = identity
            projection[table.name].update({label: field(table, k) for k, label in identity.items()})
    ddl = [f"CREATE VIEW {q(view)} AS {joined_select(chain, projection, origin)};"]
    lookup = [SET_COLUMN, *columns.values()]
    values = names(lookup)
    message = literal(
        "Duplicate alternate key on " + mapping["target"] + " (" + ", ".join(owners) + ")"
    )
    for i, table in enumerate(chain):
        local = [table.column_names[path] for path, owner in owners.items() if owner is table]
        if local:
            index = identifiers.claim(view + "/match/" + table.name)
            ddl.append(
                f"CREATE INDEX {q(index)} ON {q(table.name)} ({names([SET_COLUMN, *local])});"
            )
        # Each layer maps one-to-one to leaf entities. A missing row with
        # deferred FKs or an incomplete (NULL) tuple cannot match a second row.
        identity = identities[tuple(table.key)]
        matches = " AND ".join(
            f"{q(label)} = NEW.{q(table.column_names[k])}" for k, label in identity.items()
        )
        current = f"SELECT {values} FROM {q(view)} WHERE {matches}"
        duplicate = f"SELECT 1 FROM {q(view)} WHERE ({values}) = ({current}) LIMIT 1 OFFSET 1"
        watched = list(dict.fromkeys([*(table.column_names[k] for k in table.key), *local]))
        if i + 1 < len(chain):
            watched.extend(
                table.column_names[k]
                for k in chain[i + 1].key
                if table.column_names[k] not in watched
            )
        for event, label in (("INSERT", "insert"), ("UPDATE OF " + names(watched), "update")):
            trigger = identifiers.claim(f"{view}/{label}/{table.name}")
            table.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(table.name)} BEGIN\n"
                f"    SELECT RAISE(ABORT, {message}) WHERE EXISTS ({duplicate});\nEND;"
            )
    mapping.update(
        status="sqlite", view=view, columns=lookup, identity_columns=identities[tuple(leaf.key)]
    )
    return ddl
