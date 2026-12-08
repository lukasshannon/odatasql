"""Enforce navigation binding casts and named origins through entity containment."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.sqlite.storage.columns import literal, names, q
from odatasql.sqlite.storage.resources import SET_COLUMN

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.navigation.bindings import ResolvedBinding
    from odatasql.sqlite.storage.identifiers import SqlNames


@dataclass(frozen=True)
class Identity:
    """Expressions for the logical key of an endpoint at one location."""

    table: Table
    keys: dict[str, str]


class UnrepresentedPath(ValueError):
    """The current storage cannot identify every occurrence along this binding."""


def endpoint_identity(table: Table, pairs: list[tuple[str, str]]) -> Identity:
    """Translate physical relationship columns to the referenced entity's logical key."""
    columns = {target: child for child, target in pairs}
    return Identity(
        table, {key: f"edge.{q(columns[table.column_names[key]])}" for key in table.key}
    )


class Conditions:
    """Build SQL predicates and collect the tables whose writes can change them."""

    def __init__(self, tables: dict[str, Table], ancestry: dict[str, tuple[str, ...]]) -> None:
        self.tables = tables
        self.ancestry = ancestry
        self.watched: set[str] = set()
        self.type_by_table = {table.name: entity for entity, table in tables.items()}

    def membership(self, identity: Identity, typ: str, label: str) -> str:
        """Match a subtype row using the complete identity of the represented endpoint."""
        actual = self.type_by_table[identity.table.name]
        if typ in self.ancestry[actual]:
            return "1"
        if actual not in self.ancestry[typ]:
            return "0"
        target = self.tables[typ]
        if not identity.keys.keys() <= target.column_names.keys():
            raise UnrepresentedPath
        where = " AND ".join(
            f"{label}.{q(target.column_names[key])} = {expression}"
            for key, expression in identity.keys.items()
        )
        self.watched.add(target.name)
        return f"EXISTS (SELECT 1 FROM {q(target.name)} AS {label} WHERE {where})"

    def resource(self, identity: Identity, resource: dict, label: str) -> str:
        """Identify the entity set or the actual entity bound to a named singleton."""
        if resource["kind"] == "EntitySet":
            if scope := identity.keys.get(SET_COLUMN):
                return f"{scope} = {literal(resource['origin'])}"
            return "1"  # This hierarchy has a single representable named origin.
        binding = resource["singleton_binding"]
        represented = self.tables[resource["entity_type"]]
        columns = {target: child for child, target in binding["key_columns"]}
        shared = identity.keys.keys() & represented.key.keys()
        if shared != identity.keys.keys() and shared != represented.key.keys():
            raise UnrepresentedPath
        where = " AND ".join(
            f"{label}.{q(columns[represented.column_names[key]])} = {identity.keys[key]}"
            for key in identity.keys
            if key in shared
        )
        self.watched.add(binding["table"])
        return f"EXISTS (SELECT 1 FROM {q(binding['table'])} AS {label} WHERE {where})"

    def source(
        self, source: Identity, rule: ResolvedBinding, registries: dict[str, dict], nodes: int
    ) -> str:
        """Walk typed containment ownership backwards from the stored navigation source."""
        endpoint = rule.source
        needed_type = self.membership(source, endpoint.source_types[nodes], f"type{nodes}")
        if nodes == 0:
            root = self.resource(source, rule.resource, "root_binding")
            return f"({needed_type} AND {root})"
        registry = registries.get(endpoint.containment[nodes - 1])
        if not registry or SET_COLUMN not in source.keys:
            raise UnrepresentedPath
        owner_name = registry["owner_table"]
        if owner_name not in self.type_by_table:
            raise UnrepresentedPath
        owner = self.tables[self.type_by_table[owner_name]]
        owner_columns = {column: key for key, column in registry["owner_columns"].items()}
        if not all(owner.column_names[key] in owner_columns for key in owner.key):
            raise UnrepresentedPath
        alias = f"scope{nodes}"
        owner_identity = Identity(
            owner,
            {key: f"{alias}.{q(owner_columns[owner.column_names[key]])}" for key in owner.key},
        )
        self.watched.add(registry["table"])
        parent = self.source(owner_identity, rule, registries, nodes - 1)
        return (
            f"({needed_type} AND EXISTS (SELECT 1 FROM {q(registry['table'])} AS {alias} "
            f"WHERE {alias}.{q(registry['scope_column'])} = {source.keys[SET_COLUMN]} "
            f"AND {alias}.{q('@owned')} AND {parent}))"
        )


def narrower(
    left: ResolvedBinding, right: ResolvedBinding, ancestry: dict[str, tuple[str, ...]]
) -> bool:
    """Order matching casts by type refinement at each source and target segment."""
    left_types = (*left.source.source_types, left.source.entity_type)
    right_types = (*right.source.source_types, right.source.entity_type)
    return left_types != right_types and all(
        ancestor in ancestry[typ] for typ, ancestor in zip(left_types, right_types, strict=True)
    )


def install_guard(
    name: str,
    edge: Table,
    predicate: str,
    watched: list[Table],
    identifiers: SqlNames,
    edge_is_dependency: bool,
) -> tuple[Table, str]:
    """Use a deferred FK to validate the final relationship state at commit."""
    prefix = f"@binding/{name}"
    key, valid = "@id", "@valid"
    props = {
        field: Element("Property", Name=field, Type="Edm.Int32", Nullable="false")
        for field in (key, valid)
    }
    guard = type(edge)(identifiers.claim(prefix), props, {key: props[key]})
    table, key_sql, valid_sql = q(guard.name), q(key), q(valid)
    guard.constraints.extend(
        [
            f"CHECK ({key_sql} = 1)",
            f"CHECK ({valid_sql} IN (0, 1))",
            f"FOREIGN KEY ({valid_sql}) REFERENCES {table} ({key_sql}) DEFERRABLE INITIALLY DEFERRED",
        ]
    )
    view = identifiers.claim(prefix + "/violations")
    edge_keys = [edge.column_names.get(key, key) for key in edge.key]
    guard.views.append(
        f"CREATE VIEW {q(view)} AS SELECT {names(edge_keys)} FROM {q(edge.name)} AS edge WHERE {predicate};"
    )
    condition = f"NOT EXISTS (SELECT 1 FROM {q(view)})"
    new_edge = " AND ".join(f"{q(field)} = NEW.{q(field)}" for field in edge_keys)
    for watched_table in watched:
        for event in ("INSERT", "UPDATE", "DELETE"):
            checked = condition
            if watched_table is edge and not edge_is_dependency:
                # An edge write can only add a violation on the new key when
                # the rest of the relation is already valid.
                local = (
                    f"NOT EXISTS (SELECT 1 FROM {q(view)} WHERE {new_edge})"
                    if event != "DELETE"
                    else "1"
                )
                checked = f"CASE WHEN {valid_sql} THEN ({local}) ELSE ({condition}) END"
            refresh = f"UPDATE {table} SET {valid_sql} = ({checked});"
            trigger = identifiers.claim(f"{prefix}/{watched_table.name}/{event.lower()}")
            watched_table.triggers.append(
                f"CREATE TRIGGER {q(trigger)} AFTER {event} ON {q(watched_table.name)} BEGIN {refresh} END;"
            )
        watched_table.requires_recursive_triggers = True
    for event in ("INSERT", "UPDATE", "DELETE"):
        trigger = identifiers.claim(f"{prefix}/guard/{event.lower()}")
        when = (
            f" WHEN NEW.{valid_sql} = 1 AND OLD.{valid_sql} = 0 AND NOT ({condition})"
            if event == "UPDATE"
            else ""
        )
        guard.triggers.append(
            f"CREATE TRIGGER {q(trigger)} BEFORE {event} ON {table}{when} BEGIN "
            "SELECT RAISE(ABORT, 'Invalid navigation binding guard write'); END;"
        )
    return guard, f"INSERT INTO {table} ({key_sql}, {valid_sql}) VALUES (1, 1);"


def enforce_path_bindings(
    model: Model,
    rules: list[ResolvedBinding],
    relationships: list[dict],
    tables: dict[str, Table],
    bridges: list[Table],
    registries: dict[str, dict],
    resources: dict,
    identifiers: SqlNames,
    support_tables: list[Table],
) -> tuple[list[Table], list[str], list[dict]]:
    """Apply the most specific representable entity path for each named source resource."""
    ancestry = {entity: tuple(model.lineage(entity)) for entity in model.entities}
    by_name = {table.name: table for table in [*tables.values(), *bridges, *support_tables]}
    relation_by_nav = {path: rel for rel in relationships for path in rel["navigation_sources"]}
    views: dict[str, set[str]] = defaultdict(set)
    for container in resources.values():
        for resource in container["resources"].values():
            views[resource["origin"]].add(resource["declaration"])
    groups: dict[tuple[str, str, tuple[str, ...]], dict[str, ResolvedBinding]] = defaultdict(dict)
    for rule in rules:
        if rule.source.entity_path and rule.source.navigation in relation_by_nav:
            key = (rule.resource["declaration"], rule.source.navigation, rule.source.containment)
            groups[key][rule.source.path] = rule

    checks: dict[str, list[str]] = defaultdict(list)
    dependencies: dict[str, set[str]] = defaultdict(set)
    edges = {}
    report = []
    for (_, navigation, _), group in sorted(groups.items()):
        if not any("/" in path for path in group):
            continue
        candidates = [group[path] for path in sorted(group)]
        root = candidates[0].resource
        if len(views[root["origin"]]) > 1 or any(
            rule.destination is None
            or len(set(rule.source.source_types)) != len(rule.source.source_types)
            or len(set(rule.source.containment)) != len(rule.source.containment)
            for rule in candidates
        ):
            continue
        relation = relation_by_nav[navigation]
        name = relation["id"]
        role = relation["navigation_sources"][navigation]
        if role not in ("principal", "dependent"):
            continue
        if relation["principal"] not in tables or relation["dependent"] not in tables:
            continue
        principal, dependent = tables[relation["principal"]], tables[relation["dependent"]]
        if "link_table" in relation:
            edge = by_name[relation["link_table"]]
            endpoints = {
                side: endpoint_identity(endpoint, relation["link_columns"][side])
                for side, endpoint in (("principal", principal), ("dependent", dependent))
            }
            present = "1"
        else:
            edge = dependent
            endpoints = {
                "principal": endpoint_identity(principal, relation["sql_columns"]),
                "dependent": Identity(
                    edge, {key: f"edge.{q(edge.column_names[key])}" for key in edge.key}
                ),
            }
            present = " AND ".join(
                f"edge.{q(child)} IS NOT NULL" for child, _ in relation["sql_columns"]
            )
        source = endpoints[role]
        target = endpoints["principal" if role == "dependent" else "dependent"]
        sql = Conditions(tables, ancestry)
        match, allowed = [], []
        try:
            for rule in candidates:
                destination = rule.destination
                assert destination is not None
                owner = sql.source(source, rule, registries, len(rule.source.containment))
                cast = sql.membership(target, rule.source.entity_type, "path_target")
                match.append(f"({owner} AND {cast})")
                origin = sql.resource(target, destination, "target_binding")
                actual = sql.membership(target, destination["entity_type"], "target_type")
                allowed.append(f"({origin} AND {actual})")
        except UnrepresentedPath:
            continue
        for index, rule in enumerate(candidates):
            more_specific = [
                cond
                for other, cond in zip(candidates, match, strict=True)
                if narrower(other, rule, ancestry)
            ]
            precedence = "" if not more_specific else f" AND NOT ({' OR '.join(more_specific)})"
            checks[name].append(
                f"({present} AND {match[index]}{precedence} AND NOT {allowed[index]})"
            )
            report.append(
                {
                    "resource": root["declaration"],
                    "declared_path": rule.declared_path,
                    "path": rule.source.path,
                    "target": rule.target_path,
                    "relationship": name,
                }
            )
        dependencies[name].update(sql.watched)
        edges[name] = edge
    guards, ddl = [], []
    for name, predicates in sorted(checks.items()):
        edge = edges[name]
        watched = [by_name[table] for table in sorted(dependencies[name] | {edge.name})]
        guard, insert = install_guard(
            name,
            edge,
            " OR ".join(predicates),
            watched,
            identifiers,
            edge.name in dependencies[name],
        )
        guards.append(guard)
        ddl.append(insert)
    return guards, ddl, report
