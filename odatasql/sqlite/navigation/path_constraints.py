"""Enforce navigation binding casts and named origins in SQLite."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.sqlite.storage.columns import literal, names, q
from odatasql.sqlite.storage.resources import SET_COLUMN
from odatasql.sqlite.storage.structured import runtime_type_column

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.navigation.bindings import NavigationStep, ResolvedBinding
    from odatasql.sqlite.navigation.complex_navigations import ComplexNavigation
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

    def __init__(
        self,
        model: Model,
        tables: dict[str, Table],
        ancestry: dict[str, tuple[str, ...]],
        physical_tables: dict[str, Table],
        collections: dict[str, dict],
        registries: dict[tuple[str, str], list[tuple[str, dict]]],
    ) -> None:
        self.model = model
        self.tables = tables
        self.ancestry = ancestry
        self.physical_tables = physical_tables
        self.collections = collections
        self.registries = registries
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

    def source(self, source: Identity, rule: ResolvedBinding, index: int) -> str:
        """Walk from the navigation owner to the declared resource through containment scopes."""
        endpoint = rule.source
        root, casts = self.complex_source(source, endpoint.steps[index])
        needed_type = self.membership(root, endpoint.source_types[index], f"type{index}")
        if index == 0:
            origin = self.resource(root, rule.resource, "root_binding")
        else:
            origin = self.containment_owner(root, rule, index)
        return " AND ".join(f"({test})" for test in (needed_type, origin, *casts))

    def containment_owner(self, child: Identity, rule: ResolvedBinding, index: int) -> str:
        """Match the physical occurrences of this containment step using the child's scope."""
        step = rule.source.steps[index - 1]
        typ = rule.source.source_types[index - 1]
        matches = []
        scope = child.keys.get(SET_COLUMN)
        if scope is None:
            raise UnrepresentedPath
        for owner_type, registry in self.registries.get((step.navigation, step.storage_path), ()):
            if owner_type not in self.ancestry[typ] and typ not in self.ancestry[owner_type]:
                continue
            owner = self.physical_tables[registry["owner_table"]]
            columns = {column: key for key, column in registry["owner_columns"].items()}
            if not all(owner.column_names[key] in columns for key in owner.key):
                raise UnrepresentedPath
            alias = f"scope{index}"
            identity = Identity(
                owner,
                {key: f"{alias}.{q(columns[owner.column_names[key]])}" for key in owner.key},
            )
            self.watched.add(registry["table"])
            parent = self.source(identity, rule, index - 1)
            matches.append(
                f"EXISTS (SELECT 1 FROM {q(registry['table'])} AS {alias} "
                f"WHERE {alias}.{q(registry['scope_column'])} = {scope} "
                f"AND {alias}.{q('@owned')} AND ({parent}))"
            )
        if not matches:
            raise UnrepresentedPath
        return " OR ".join(matches)

    def complex_source(self, source: Identity, step: NavigationStep) -> tuple[Identity, list[str]]:
        """Find the owner entity and evaluate casts on its actual complex values."""
        root = source
        chain = []
        # Work from the entity outward to recover each collection's absolute CSDL path.
        while layout := self.collections.get(root.table.name):
            if "recursion" in layout:
                raise UnrepresentedPath
            chain.append((root, layout["property"]))
            parent = self.physical_tables[layout["owner_table"]]
            by_column = {parent.column_names[key]: key for key in parent.key}
            parent_keys = {
                by_column[destination]: root.keys[key]
                for key, destination in layout["owner_reference"]
                if destination in by_column
            }
            if parent_keys.keys() != parent.key.keys():
                raise UnrepresentedPath
            root = Identity(parent, parent_keys)
        locations = [("", root)]
        prefix = ""
        for identity, local_path in reversed(chain):
            relative = local_path.removeprefix("value/") if prefix else local_path
            prefix = f"{prefix}/{relative}" if prefix else relative
            locations.append((prefix, identity))
        if prefix and not step.storage_path.startswith(prefix + "/"):
            raise UnrepresentedPath
        if root.table.name not in self.type_by_table:
            raise UnrepresentedPath
        predicates = []
        for path, typ in step.complex_types:
            prefix, identity = next(
                (prefix, identity)
                for prefix, identity in reversed(locations)
                if not prefix or path == prefix or path.startswith(prefix + "/")
            )
            local = "value" + path.removeprefix(prefix) if prefix else path
            node = identity.table.complex_nodes.get(local)
            if node is None:
                raise UnrepresentedPath
            if typ in self.model.lineage(node.type_name, "ComplexType"):
                continue
            if node.type_name not in self.model.lineage(typ, "ComplexType"):
                return root, ["0"]
            column = runtime_type_column(self.model, identity.table, local)
            types = sorted(self.model.with_subtypes((typ,)))
            keys = " AND ".join(
                f"value.{q(identity.table.column_names[key])} = {expr}"
                for key, expr in identity.keys.items()
            )
            predicates.append(
                f"EXISTS (SELECT 1 FROM {q(identity.table.name)} AS value WHERE {keys} "
                f"AND value.{q(column)} IN ({', '.join(map(literal, types))}))"
            )
            self.watched.add(identity.table.name)
        return root, predicates


def narrower(
    left: ResolvedBinding, right: ResolvedBinding, ancestry: dict[str, tuple[str, ...]]
) -> bool:
    """Order matching casts by type refinement at each source and target segment."""

    def types(rule: ResolvedBinding) -> tuple[str, ...]:
        endpoint = rule.source
        return (
            *endpoint.source_types,
            *(typ for step in endpoint.steps for _, typ in step.complex_types),
            endpoint.entity_type,
        )

    left_types, right_types = types(left), types(right)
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
    complex_locations: dict[str, ComplexNavigation],
    collections: list[dict],
) -> tuple[list[Table], list[str], list[dict]]:
    """Apply the most specific representable path for each named source resource."""
    ancestry = {entity: tuple(model.lineage(entity)) for entity in model.entities}
    cast_types = {
        typ for rule in rules for step in rule.source.steps for _, typ in step.complex_types
    }
    all_ancestry = ancestry | {typ: tuple(model.lineage(typ, "ComplexType")) for typ in cast_types}
    owners = {layout["collection_table"]: layout for layout in collections}
    entity_tables = {typ: tables[typ] for typ in model.entities}
    by_name = {table.name: table for table in [*tables.values(), *bridges, *support_tables]}
    relation_by_nav = {path: rel for rel in relationships for path in rel["navigation_sources"]}
    views: dict[str, set[str]] = defaultdict(set)
    for container in resources.values():
        for resource in container["resources"].values():
            views[resource["origin"]].add(resource["declaration"])
    complex_navigations: dict[str, list[ComplexNavigation]] = defaultdict(list)
    for location in complex_locations.values():
        if location.binding_source:
            complex_navigations[location.declaration].append(location)
    locations_by_source = {loc.source_name: loc for loc in complex_locations.values()}
    scope_steps: dict[tuple[str, str], list[tuple[str, dict]]] = defaultdict(list)
    for name, registry in registries.items():
        if scope_location := locations_by_source.get(name):
            if scope_location.binding_source is not None:
                typ, path = scope_location.binding_source
                scope_steps[scope_location.declaration, path].append((typ, registry))
        else:
            typ, _, path = name.rpartition(".")
            scope_steps[name, path].append((typ, registry))

    groups: dict[tuple[str, str, tuple[tuple[str, str], ...]], dict[str, ResolvedBinding]] = (
        defaultdict(dict)
    )
    for rule in rules:
        endpoint = rule.source
        final = endpoint.steps[-1]
        containment = tuple((step.navigation, step.storage_path) for step in endpoint.steps[:-1])
        if not final.complex_types and final.navigation in relation_by_nav:
            key = (rule.resource["declaration"], final.navigation, containment)
            groups[key][endpoint.path] = rule
        else:
            source_type = endpoint.source_types[-1]
            for location in complex_navigations[final.navigation]:
                assert location.binding_source is not None
                typ, source_path = location.binding_source
                if source_path == final.storage_path and (
                    typ in ancestry[source_type] or source_type in ancestry[typ]
                ):
                    key = (rule.resource["declaration"], location.source_name, containment)
                    groups[key][endpoint.path] = rule

    checks: dict[str, list[str]] = defaultdict(list)
    dependencies: dict[str, set[str]] = defaultdict(set)
    edges = {}
    report = []
    for (_, navigation, containment), group in sorted(groups.items()):
        relation = relation_by_nav[navigation]
        complex_location = complex_locations.get(relation["id"])
        if complex_location is not None and complex_location.source_name != navigation:
            complex_location = None
        complex_source = complex_location is not None
        if not containment and not any(("." if complex_source else "/") in path for path in group):
            continue
        candidates = [group[path] for path in sorted(group)]
        root = candidates[0].resource
        if (
            len(set(containment)) != len(containment)
            or len(views[root["origin"]]) > 1
            or any(
                rule.destination is None
                or len(set(rule.source.source_types)) != len(rule.source.source_types)
                for rule in candidates
            )
        ):
            continue
        name = relation["id"]
        role = relation["navigation_sources"][navigation]
        if role not in ("principal", "dependent"):
            continue
        endpoint_tables = tables if complex_source else entity_tables
        if (
            relation["principal"] not in endpoint_tables
            or relation["dependent"] not in endpoint_tables
        ):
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
            columns = relation.get("foreign_key_columns", relation["sql_columns"])
            endpoints = {
                "principal": endpoint_identity(principal, columns),
                "dependent": Identity(
                    edge, {key: f"edge.{q(edge.column_names[key])}" for key in edge.key}
                ),
            }
            present = " AND ".join(f"edge.{q(child)} IS NOT NULL" for child, _ in columns)
        source = endpoints[role]
        target = endpoints["principal" if role == "dependent" else "dependent"]
        sql = Conditions(model, entity_tables, ancestry, by_name, owners, scope_steps)
        match, allowed = [], []
        try:
            for rule in candidates:
                destination = rule.destination
                assert destination is not None
                owner = sql.source(source, rule, len(containment))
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
                if narrower(other, rule, all_ancestry)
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
