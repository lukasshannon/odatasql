"""Enforce a scalar inverse only for rows of the subtype declaring the navigation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from odatasql.sqlite.storage.columns import literal, names, q
from odatasql.sqlite.storage.joined_keys import joined_identities, participating_tables
from odatasql.sqlite.storage.structured import owned_table

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.storage.identifiers import SqlNames


def install_cardinality(
    path: str,
    multiplicity: str,
    lineage: Sequence[Table],
    endpoint: Table,
    edge: Table,
    edge_columns: Sequence[tuple[str, str]],
    identifiers: SqlNames,
) -> tuple[Table, dict]:
    """Give each qualifying subtype row a database-maintained proof of its edge count.

    A deferred foreign key requires a proof at commit. Loaders can therefore insert
    the subtype or its links first, or swap assignments in a single transaction.
    """
    leaf = lineage[0]
    prefix = "@cardinality/" + path
    proof, owner_reference = owned_table(leaf, leaf.column_names, identifiers.claim(prefix))
    proof_key = list(owner_reference)
    leaf_key = list(owner_reference.values())
    leaf.constraints.append(
        f"FOREIGN KEY ({names(leaf_key)}) REFERENCES {q(proof.name)} ({names(proof_key)}) "
        "DEFERRABLE INITIALLY DEFERRED"
    )

    # Include the identity translation if a subtype introduced a natural key
    # below a keyless ancestor. Other inherited keys can be joined directly.
    chain = participating_tables(lineage, [endpoint])
    scope_sql, labels = joined_identities(chain)
    scope = identifiers.claim(prefix + "/scope")
    valid = identifiers.claim(prefix + "/valid")
    proof.views.append(f"CREATE VIEW {q(scope)} AS {scope_sql};")
    by_target = {target: source for source, target in edge_columns}
    edge_key = [by_target[endpoint.column_names[k]] for k in endpoint.key]
    base_labels = labels[endpoint.name]
    leaf_labels = labels[leaf.name]
    match = " AND ".join(
        f"e.{q(col)} = s.{q(key)}" for col, key in zip(edge_key, base_labels, strict=True)
    )
    # Stop after the second match even if a base-only owner has many links.
    count = f"(SELECT count(*) FROM (SELECT 1 FROM {q(edge.name)} AS e WHERE {match} LIMIT 2))"
    predicate = "= 1" if multiplicity == "1" else "<= 1"
    primary_key = [edge.column_names.get(k, k) for k in edge.key]
    if primary_key[: len(edge_key)] != edge_key:
        lookup = identifiers.claim(prefix + "/lookup")
        edge.indexes.append(f"CREATE INDEX {q(lookup)} ON {q(edge.name)} ({names(edge_key)});")
    proof.views.append(
        f"CREATE VIEW {q(valid)} AS SELECT s.* FROM {q(scope)} AS s WHERE {count} {predicate};"
    )

    def matches(view_keys: Sequence[str], row: str, columns: Sequence[str]) -> str:
        return " AND ".join(
            f"{q(key)} = {row}.{q(col)}" for key, col in zip(view_keys, columns, strict=True)
        )

    # A direct write to the auxiliary table must satisfy the same predicate as
    # an automatically refreshed row. The reverse FK protects against removal.
    admitted = matches(leaf_labels, "NEW", proof_key)
    for event in ("INSERT", "UPDATE"):
        trigger = identifiers.claim(f"{prefix}/verify/{event.lower()}")
        proof.triggers.append(
            f"CREATE TRIGGER {q(trigger)} BEFORE {event} ON {q(proof.name)} BEGIN\n"
            f"    SELECT RAISE(ABORT, {literal('Invalid cardinality for ' + path)}) "
            f"WHERE NOT EXISTS (SELECT 1 FROM {q(valid)} WHERE {admitted});\nEND;"
        )

    def refresh(
        table: Table,
        view_keys: list[str],
        key_columns: list[str],
        watched: list[str],
        *,
        links: bool,
    ) -> None:
        """Refresh the old and new owners touched by a link or identity change."""
        events = [
            ("insert", "INSERT", ["NEW"]),
            ("update", "UPDATE OF " + names(watched), ["OLD", "NEW"]),
        ]
        if links:
            events.append(("delete", "DELETE", ["OLD"]))
        for label, event, rows in events:
            affected = " OR ".join("(" + matches(view_keys, row, key_columns) + ")" for row in rows)
            select = f"SELECT {names(leaf_labels)} FROM"
            commands = []
            if table is leaf and not links and label == "update":
                # The old leaf key can have disappeared from the joined view.
                commands.append(
                    f"DELETE FROM {q(proof.name)} WHERE {matches(proof_key, 'OLD', leaf_key)};"
                )
            commands.extend(
                (
                    f"DELETE FROM {q(proof.name)} WHERE ({names(proof_key)}) IN ({select} {q(scope)} WHERE {affected});",
                    f"INSERT INTO {q(proof.name)} ({names(proof_key)}) {select} {q(valid)} WHERE {affected};",
                )
            )
            trigger = identifiers.claim(f"{prefix}/{table.name}/{label}")
            body = "\n    ".join(commands)
            table.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(table.name)} BEGIN\n    {body}\nEND;"
            )

    for i, table in enumerate(chain):
        keys = [table.column_names[k] for k in table.key]
        watched = keys.copy()
        if i + 1 < len(chain):
            # An update can move this natural key to a different keyless base row.
            watched.extend(table.column_names[k] for k in chain[i + 1].key if k not in table.key)
        refresh(table, labels[table.name], keys, watched, links=False)
    refresh(edge, base_labels, edge_key, edge_key, links=True)
    # REPLACE may delete a conflicting link belonging to a different owner.
    leaf.requires_recursive_triggers = True
    return proof, {"multiplicity": multiplicity, "table": proof.name, "columns": proof_key}
