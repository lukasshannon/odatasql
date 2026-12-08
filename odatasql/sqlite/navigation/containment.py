"""Bind each implicit entity-set URL to the typed key of its containing owner."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.sqlite.storage.columns import literal, names, q, reference_property
from odatasql.sqlite.storage.resources import SET_COLUMN

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.navigation.complex_navigations import ComplexNavigation
    from odatasql.sqlite.storage.identifiers import SqlNames


def scope_registry(
    path: str,
    child: Table,
    owner: Table,
    owner_cols: Sequence[str],
    identifiers: SqlNames,
    named_origins: set[str],
) -> Table:
    """Associate a navigation URL with at most one complete, typed owner key."""
    scope = q(SET_COLUMN)
    scope_prop = reference_property(child.key[SET_COLUMN])
    registry = type(child)(
        identifiers.claim("@containment/" + path),
        {SET_COLUMN: scope_prop},
        {SET_COLUMN: scope_prop},
    )
    owner_props = {owner.column_names[key]: prop for key, prop in owner.key.items()}
    registry_cols = ["owner__" + name for name in owner_cols]
    for col, parent in zip(registry_cols, owner_cols, strict=True):
        registry.props[col] = reference_property(owner_props[parent])
        registry.references.add(col)

    presence = q("@owned")
    owner_fields = names(registry_cols)
    all_present = " AND ".join(q(col) + " IS NOT NULL" for col in registry_cols)
    all_absent = " AND ".join(q(col) + " IS NULL" for col in registry_cols)
    registry.comparison_columns["@owned"] = f"{presence} INTEGER AS ({all_present}) VIRTUAL"
    registry.constraints.extend(
        [
            f"CHECK (length({scope}) > 0)",
            f"CHECK ({presence} OR ({all_absent}))",
            f"UNIQUE ({owner_fields})",
            f"UNIQUE ({scope}, {owner_fields})",
            f"FOREIGN KEY ({owner_fields}) REFERENCES {q(owner.name)} ({names(owner_cols)}) ON DELETE CASCADE",
        ]
    )
    if named_origins:
        reserved = ", ".join(literal(origin) for origin in sorted(named_origins))
        registry.constraints.append(f"CHECK (NOT {presence} OR {scope} NOT IN ({reserved}))")

    return registry


def bind_scope(
    path: str,
    child: Table,
    owner: Table,
    pairs: list[tuple[str, str]],
    identifiers: SqlNames,
    named_origins: set[str],
) -> Table:
    """Register ownership using the foreign-key fields stored on each contained row."""
    child_cols, owner_cols = zip(*pairs, strict=True)
    registry = scope_registry(path, child, owner, owner_cols, identifiers, named_origins)
    registry_cols = ["owner__" + name for name in owner_cols]
    owner_fields = names(registry_cols)
    scope, presence, table = q(SET_COLUMN), q("@owned"), q(registry.name)
    registry.constraints.append(f"UNIQUE ({scope}, {presence})")
    # SQLite skips composite FKs containing NULL. A second FK compares the
    # presence bit so detaching a row cannot bypass its registered owner.
    flag = child.relationship_column_names.claim("@owned/" + path)
    present = " AND ".join(q(col) + " IS NOT NULL" for col in child_cols)
    child.comparison_columns[flag] = f"{q(flag)} INTEGER AS ({present}) VIRTUAL"
    child.constraints.extend(
        [
            f"FOREIGN KEY ({scope}, {q(flag)}) REFERENCES {table} ({scope}, {presence})",
            f"FOREIGN KEY ({scope}, {names(child_cols)}) REFERENCES {table} ({scope}, {owner_fields})",
        ]
    )
    values = ", ".join(f"CASE WHEN NEW.{q(flag)} THEN NEW.{q(col)} END" for col in child_cols)
    # Avoid OR REPLACE evicting a live owner's previous registration, even
    # when the surrounding child statement uses that conflict policy.
    same_owner = " AND ".join(
        f"{q(col)} = NEW.{q(source)}" for col, source in zip(registry_cols, child_cols, strict=True)
    )
    register = (
        f"INSERT INTO {table} ({scope}, {owner_fields}) SELECT NEW.{scope}, {values} "
        f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {scope} = NEW.{scope} OR ({same_owner}));"
    )
    # A partially loaded scope can gain an owner once every row in it agrees.
    # The presence FK prevents changing a single row underneath unowned siblings.
    assignments = ", ".join(
        f"{q(col)}=NEW.{q(source)}" for col, source in zip(registry_cols, child_cols, strict=True)
    )
    complete = (
        f"UPDATE {table} SET {assignments} WHERE {scope}=NEW.{scope} AND NOT {presence} "
        f"AND NEW.{q(flag)} AND NOT EXISTS (SELECT 1 FROM {table} WHERE {same_owner});"
    )
    for action, event in (
        ("insert", "INSERT"),
        ("update", "UPDATE OF " + names([SET_COLUMN, *child_cols])),
    ):
        trigger = identifiers.claim(f"@containment/{action}/{path}")
        child.triggers.append(
            f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(child.name)} BEGIN {register} {complete} END;"
        )

    # Bound sets belong to their owner even when empty. An unbound scope with
    # no remaining child rows has no owner whose deletion could clean it up.
    forget = (
        f"DELETE FROM {table} WHERE {scope}=OLD.{scope} AND NOT {presence} "
        f"AND NOT EXISTS (SELECT 1 FROM {q(child.name)} WHERE {scope}=OLD.{scope});"
    )
    for action, event in (("delete", "DELETE"), ("move", "UPDATE OF " + scope)):
        trigger = identifiers.claim(f"@containment/{action}/{path}")
        child.triggers.append(
            f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(child.name)} BEGIN {forget} END;"
        )
    return registry


def bind_owner_reference(
    path: str,
    child: Table,
    owner: Table,
    source_scope: str,
    identifiers: SqlNames,
    named_origins: set[str],
) -> Table:
    """Register the implicit set when the containing row references a scalar target."""
    owner_cols = [owner.column_names[key] for key in owner.key]
    registry = scope_registry(path, child, owner, owner_cols, identifiers, named_origins)
    registry_cols = ["owner__" + col for col in owner_cols]
    registry.required.update(registry_cols)
    scope, source, table = q(SET_COLUMN), q(source_scope), q(registry.name)
    owner.constraints.append(
        f"FOREIGN KEY ({source}, {names(owner_cols)}) "
        f"REFERENCES {table} ({scope}, {names(registry_cols)})"
    )
    # Guard both unique keys explicitly. An outer INSERT OR REPLACE must
    # never transfer another owner's existing registration.
    owner_values = ", ".join("NEW." + q(col) for col in owner_cols)
    register = (
        f"INSERT INTO {table} ({scope}, {names(registry_cols)}) "
        f"SELECT NEW.{source}, {owner_values} WHERE NOT EXISTS "
        f"(SELECT 1 FROM {table} WHERE {scope} = NEW.{source} "
        f"OR ({names(registry_cols)}) = ({owner_values}));"
    )
    for action, event in (
        ("insert", "INSERT"),
        ("update", "UPDATE OF " + names([source_scope, *owner_cols])),
    ):
        trigger = identifiers.claim(f"@containment/register/{action}/{path}")
        owner.triggers.append(
            f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(owner.name)} "
            f"WHEN NEW.{source} IS NOT NULL BEGIN {register} END;"
        )
    return registry


def constrain_scalar_scope(path: str, registry: Table, root: Table, identifiers: SqlNames) -> None:
    """Check cardinality both when an owner claims a scope and when a target enters it."""
    scope = q(SET_COLUMN)
    owned = q("@owned")
    # Joined subtype tables represent the same entity as their root row.
    # Checking the root counts each entity once, including sibling types.
    duplicate = f"EXISTS (SELECT 1 FROM {q(root.name)} WHERE {scope}=NEW.{scope} LIMIT 1 OFFSET 1)"
    registered = f"EXISTS (SELECT 1 FROM {q(registry.name)} WHERE {scope}=NEW.{scope} AND {owned})"
    message = literal(f"{path}: single-valued containment scope has multiple entities")
    for table, guard, fields in (
        (registry, f"NEW.{owned}", list(registry.props)),
        (root, registered, [SET_COLUMN]),
    ):
        for action, event in (("insert", "INSERT"), ("update", "UPDATE OF " + names(fields))):
            trigger = identifiers.claim(f"@containment/scalar/{table.name}/{action}/{path}")
            table.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(table.name)} "
                f"WHEN {guard} AND {duplicate} BEGIN SELECT RAISE(ABORT, {message}); END;"
            )


def prevent_scope_cycles(edges: Table, parent_column: str, identifiers: SqlNames) -> None:
    """Walk the registered owner scopes when an insert or update can close a cycle."""
    scope, parent, table = q(SET_COLUMN), q(parent_column), q(edges.name)
    # Every member of an implicit set has the same containing owner. Following
    # the owner's set therefore also works across composite keys and joined types.
    ancestors = (
        f"WITH RECURSIVE ancestors(url) AS (SELECT NEW.{parent} UNION "
        f"SELECT edge.{parent} FROM {table} AS edge JOIN ancestors ON edge.{scope}=ancestors.url "
        f"WHERE edge.{parent} <> '') SELECT 1 FROM ancestors WHERE url=NEW.{scope}"
    )
    for action, event in (("insert", "INSERT"), ("update", f"UPDATE OF {scope}, {parent}")):
        trigger = identifiers.claim(f"@containment/acyclic/{action}/{edges.name}")
        edges.triggers.append(
            f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {table} WHEN NEW.{parent} <> '' "
            f"BEGIN SELECT RAISE(ABORT, 'containment cycle') WHERE EXISTS ({ancestors}); END;"
        )


def navigation_claims(
    bindings: dict[str, Table], parent_columns: dict[str, str], identifiers: SqlNames
) -> Table:
    """Give each URL one declaring navigation and, for scoped owners, one parent URL."""
    scope = q(SET_COLUMN)
    nav = q("@navigation")
    keys = [SET_COLUMN, "@navigation"]
    if parent_columns:
        keys.append("@parent_set")
    props = {
        name: Element("Property", Name=name, Type="Edm.String", Nullable="false") for name in keys
    }
    prototype = next(iter(bindings.values()))
    claims = type(prototype)(
        identifiers.claim("@containment/scopes"), props, {SET_COLUMN: props[SET_COLUMN]}
    )
    claim_fields = names(keys)
    claims.constraints.append(f"UNIQUE ({claim_fields})")
    if parent_columns:
        claims.constraints.append(f"CHECK (length({scope}) > 0)")
        prevent_scope_cycles(claims, "@parent_set", identifiers)
    table = q(claims.name)
    for path, registry in bindings.items():
        label = literal(path)
        registry.comparison_columns["@navigation"] = (
            f'{nav} TEXT AS (CASE WHEN {q("@owned")} THEN {label} END) VIRTUAL'
        )
        source_keys = [SET_COLUMN, "@navigation"]
        if parent_columns:
            parent = parent_columns.get(path)
            if parent is None:
                # The empty string ends the chain at an unscoped owner. All
                # claim FK components remain nonnull for a bound registry row.
                parent = "@parent_set"
                registry.comparison_columns[parent] = f"{q(parent)} TEXT AS ('') VIRTUAL"
            source_keys.append(parent)
        registry.constraints.append(
            f"FOREIGN KEY ({names(source_keys)}) REFERENCES {table} ({claim_fields})"
        )
        values = ", ".join("NEW." + q(col) for col in source_keys)
        claim = (
            f"INSERT INTO {table} ({claim_fields}) SELECT {values} "
            f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {scope}=NEW.{scope});"
        )
        for event in ("INSERT", "UPDATE"):
            trigger = identifiers.claim(f"@containment/claim/{event}/{path}")
            registry.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(registry.name)} "
                f"WHEN NEW.{nav} IS NOT NULL BEGIN {claim} END;"
            )
        release = (
            f"DELETE FROM {table} WHERE {scope}=OLD.{scope} AND {nav}={label} "
            f"AND NOT EXISTS (SELECT 1 FROM {q(registry.name)} WHERE {scope}=OLD.{scope} AND {nav}={label});"
        )
        for event in ("DELETE", "UPDATE"):
            trigger = identifiers.claim(f"@containment/release/{event}/{path}")
            registry.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(registry.name)} "
                f"WHEN OLD.{nav} IS NOT NULL BEGIN {release} END;"
            )
    return claims


def containment_scopes(
    model: Model,
    relationships: list[dict],
    tables: dict[str, Table],
    containers: dict,
    identifiers: SqlNames,
    locations: dict[str, ComplexNavigation],
) -> tuple[list[Table], dict[str, dict]]:
    """Bind each directly mapped containment navigation in its physical FK direction."""
    bindings = {}
    parent_columns: dict[str, str] = {}
    mappings = {}
    named_origins = {
        resource[key]
        for container in containers.values()
        for resource in container["resources"].values()
        for key in ("declaration", "origin")
    }
    for relation in relationships:
        for path, role in relation["navigation_sources"].items():
            location = locations.get(path)
            target = model.containment_targets.get(location.declaration if location else path)
            if target is None or "sql_columns" not in relation:
                continue
            pairs = relation["sql_columns"]
            if role == "principal":
                owner = tables[relation["principal"]]
                child = tables[relation["dependent"]]
                registry = bind_scope(path, child, owner, pairs, identifiers, named_origins)
                owner_cols = [col for _, col in pairs]
                scalar = relation["multiplicities"][1] != "*"
            elif role == "dependent":
                owner = tables[relation["dependent"]]
                child = tables[relation["principal"]]
                source_scope = next(col for col, target in pairs if target == SET_COLUMN)
                registry = bind_owner_reference(
                    path, child, owner, source_scope, identifiers, named_origins
                )
                owner_cols = [owner.column_names[key] for key in owner.key]
                scalar = True
            else:
                continue
            if scalar:
                root = next(model.lineage(target))
                constrain_scalar_scope(path, registry, tables[root], identifiers)
            if location and location.owner_scope is not None:
                parent_columns[path] = "owner__" + location.owner_scope
            elif SET_COLUMN in owner.key:
                parent_columns[path] = "owner__" + owner.column_names[SET_COLUMN]
            bindings[path] = registry
            mappings[path] = {
                "table": registry.name,
                "scope_column": SET_COLUMN,
                "owner_table": owner.name,
                "owner_columns": {"owner__" + col: col for col in owner_cols},
            }
    registries = list(bindings.values())
    if len(bindings) > 1:
        registries.append(navigation_claims(bindings, parent_columns, identifiers))
    elif parent_columns:
        path, parent = next(iter(parent_columns.items()))
        prevent_scope_cycles(bindings[path], parent, identifiers)
    return registries, mappings
