"""Build SQLite tables and relationship constraints from normalized CSDL."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from itertools import chain, pairwise
from xml.etree.ElementTree import Element

from odatasql.engines.sqlite import SQLiteProfile
from odatasql.provenance.source import source_report
from odatasql.schema.namespaces import edm_child, edm_children
from odatasql.sqlite.coverage import ColumnEvidence, feature_coverage
from odatasql.sqlite.navigation.bindings import ResolvedBinding
from odatasql.sqlite.navigation.containment import containment_scopes
from odatasql.sqlite.navigation.path_constraints import enforce_path_bindings
from odatasql.sqlite.navigation.relationships import (
    constrain_related_values,
    guarded_reference_column,
    install_delete_reset,
    install_dependent_delete,
    install_entity_cascade,
    install_link_delete_action,
    presence_column,
    relationship_fields,
    require_partner_reference,
    require_reciprocal_reference,
)
from odatasql.sqlite.navigation.subtype_cardinality import install_cardinality
from odatasql.sqlite.navigation.subtype_deletes import install_subtype_delete
from odatasql.sqlite.render.property_mapping import PropertyMappings, StorageTarget
from odatasql.sqlite.sources.references import EDM
from odatasql.sqlite.storage.abstract_types import require_concrete_instance
from odatasql.sqlite.storage.choices import choice_storage_type, choice_tables
from odatasql.sqlite.storage.collection_order import collection_tags, order_mapping
from odatasql.sqlite.storage.columns import (
    ascii_triggers,
    column,
    literal,
    names,
    q,
    reference_property,
)
from odatasql.sqlite.storage.enumerations import enumeration_views
from odatasql.sqlite.storage.identifiers import SqlNames
from odatasql.sqlite.storage.media import media_storage
from odatasql.sqlite.storage.open_properties import project_open_properties
from odatasql.sqlite.storage.resources import (
    LOCAL_ID,
    SET_COLUMN,
    constrain_bound_sets,
    direct_set_bindings,
    resource_mapping,
)
from odatasql.sqlite.storage.structured import (
    ComplexNode,
    StructuredValue,
    constraint_paths,
    expand_properties,
    resolve_key_property,
)
from odatasql.sqlite.strict import require_strict_coverage

from ..csdl import VALUE_FACETS, Key
from . import MappingReport
from .model import Model, Relation
from .navigation import complex_navigations
from .storage import allowed_values, alternate_keys


@dataclass
class Table:
    """Mutable layout of one physical table while the compiler allocates columns and constraints."""

    name: str
    props: dict[str, Element]
    key: dict[str, Element]
    key_aliases: dict[str, str] = field(default_factory=dict)
    column_names: dict[str, str] = field(default_factory=dict)
    required: set[str] = field(default_factory=set)
    references: set[str] = field(default_factory=set)
    comparison_columns: dict[str, str] = field(default_factory=dict)
    comparison_names: dict[str, str] = field(default_factory=dict)
    constraints: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    views: list[str] = field(default_factory=list)
    structured_values: list[StructuredValue] = field(default_factory=list)
    complex_nodes: dict[str, ComplexNode] = field(default_factory=dict)
    point_defaults: dict[str, dict] = field(default_factory=dict)
    allowed_values: dict[str, list] = field(default_factory=dict)
    required_when_present: dict[str, str] = field(default_factory=dict)
    presence_guards: dict[str, str] = field(default_factory=dict)
    structural_paths: set[str] = field(default_factory=set)

    requires_recursive_triggers: bool = False
    indexes: list[str] = field(default_factory=list)

    def add_delete_trigger(self, ddl: str) -> None:
        """Run modeled delete actions on every deletion, including SQLite REPLACE conflicts."""
        self.requires_recursive_triggers = True
        self.triggers.append(ddl)

    @cached_property
    def relationship_column_names(self) -> SqlNames:
        # Relationship mapping begins after structured properties have been expanded.
        """Reserve names already used by structural paths and physical columns before adding navigations."""
        return SqlNames(
            chain(self.structural_paths, self.column_names.values(), self.comparison_columns)
        )


def allocate_column_names(properties: Mapping[str, str]) -> dict[str, str]:
    """Reserve all original spellings before assigning suffixes to collisions."""
    assigned = {}
    occupied = {name.casefold() for name in properties.values()}
    seen = set()
    for key, preferred in properties.items():
        physical = preferred
        if preferred.casefold() in seen:
            suffix = 2
            while f"{preferred}__{suffix}".casefold() in occupied:
                suffix += 1
            physical = f"{preferred}__{suffix}"
            occupied.add(physical.casefold())
        assigned[key] = physical
        seen.add(preferred.casefold())
    return assigned


def build_tables(model: Model, table_names: SqlNames) -> dict[str, Table]:
    """Construct entity tables, including inherited key components and locally declared fields."""
    short = Counter(n.rsplit(".", 1)[-1].casefold() for n in model.entities)
    tables = {}
    for name in model.entities:
        local = name.rsplit(".", 1)[-1]
        preferred = local if short[local.casefold()] == 1 else name
        table = Table(table_names.table(preferred), {}, {})
        declared_key = None
        nav_names: set[str] = set()
        for base in model.lineage(name):
            entity = model.entities[base]
            for p in edm_children(entity, "Property"):
                prop = p.attrib["Name"]
                if prop in table.props:
                    raise ValueError(f"Duplicate property: {name}.{prop}")
                table.props[prop] = p
            nav_names.update(n.attrib["Name"] for n in edm_children(entity, "NavigationProperty"))
            for key_node in edm_children(entity, "Key"):
                if declared_key is not None:
                    raise ValueError(f"{name}: cannot redeclare a primary key")
                declared_key = Key.from_element(key_node)
        if declared_key is None:
            declaration = model.entities[name]
            version = model.type_versions[declaration]
            if version != "4.01" and not (version == "4.0" and name in model.abstract_entities):
                raise ValueError(f"{name}: missing primary key")
            identity = Element("Property", Name=LOCAL_ID, Type="Edm.String", Nullable="false")
            table.props[LOCAL_ID] = table.key[LOCAL_ID] = identity
            table.constraints.append(f"CHECK ({q(LOCAL_ID)} <> '')")
        else:
            table.key_aliases = declared_key.path_aliases(table.props.keys() | nav_names)
            table.key = {
                ref.name: resolve_key_property(model, name, table.props, ref.name)
                for ref in declared_key.refs
            }
        if model.entities[name].get("BaseType"):
            local_props = {
                p.attrib["Name"]: p for p in edm_children(model.entities[name], "Property")
            }
            inherited_keys = {
                path: prop
                for path, prop in table.key.items()
                if path.split("/", 1)[0] not in local_props
            }
            table.props = {**inherited_keys, **local_props}
        preferred_columns = {path: path for path in table.props}
        preferred_columns.update(table.key_aliases)
        table.column_names = allocate_column_names(preferred_columns)
        table.required.update(table.key)
        tables[name] = table

    validate_keyless_navigation_targets(model, tables)
    return tables


def validate_keyless_navigation_targets(model: Model, tables: dict[str, Table]) -> None:
    """Reject resource paths whose multiplicity or containment requires an OData key."""
    keyless = {entity for entity, table in tables.items() if LOCAL_ID in table.key}
    if not keyless:
        return
    for declaration, version in model.type_versions.items():
        for nav in edm_children(declaration, "NavigationProperty[@Type]"):
            collection = nav.attrib["Type"].startswith("Collection(")
            requires_key = nav.get("ContainsTarget") == "true" if collection else version == "4.0"
            if requires_key and (target := model.navigation_target(nav)) in keyless:
                path = f"{declaration.attrib['Name']}.{nav.attrib['Name']}"
                raise ValueError(f"{path}: navigation requires an OData key on {target}")


def configure_storage_keys(
    model: Model,
    tables: dict[str, Table],
    containers: dict,
    shared: Collection[str],
    identifiers: SqlNames,
) -> tuple[dict[str, list[str]], list[Table]]:
    """Install set identity and enforce concrete subtype membership along each inheritance chain."""
    resource_types = {
        (res["declaration"] if res["kind"] == "Singleton" else res["origin"], res["entity_type"])
        for container in containers.values()
        for res in container["resources"].values()
    }
    lineages = {name: tuple(model.lineage(name)) for name in tables}
    known_origins = {origin for origin, _ in resource_types}
    for entity, table in tables.items():
        if lineages[entity][0] not in shared:
            continue
        prop = Element("Property", Name=SET_COLUMN, Type="Edm.String", Nullable="false")
        table.key = {SET_COLUMN: prop, **table.key}
        table.props[SET_COLUMN] = prop
        table.column_names[SET_COLUMN] = SET_COLUMN
        table.required.add(SET_COLUMN)
        allowed = {
            origin
            for origin, typ in resource_types
            if typ in lineages[entity] or entity in lineages[typ]
        }
        scope = q(SET_COLUMN)
        table.constraints.append(f"CHECK (length({scope}) > 0)")
        # A navigation can reach entities outside named sets. An explicit
        # origin for those rows must still differ from incompatible named sets.
        incompatible = sorted(known_origins - allowed)
        if incompatible:
            table.constraints.append(
                f"CHECK ({scope} NOT IN ({', '.join(map(literal, incompatible))}))"
            )

    children = defaultdict(list)
    for entity, table in tables.items():
        base = model.entities[entity].get("BaseType")
        if base:
            base = model.resolve(base)
            parent = tables[base]
            children[base].append(entity)
            if LOCAL_ID in parent.key and LOCAL_ID not in table.key:
                # This subtype introduces an OData key. Keep a one-to-one link
                # to the parent row, whose identity is local to the database.
                table.props[LOCAL_ID] = parent.key[LOCAL_ID]
                table.column_names[LOCAL_ID] = LOCAL_ID
                table.required.add(LOCAL_ID)
                table.constraints.append(
                    f"UNIQUE ({names(table.column_names[k] for k in parent.key)})"
                )
            child_keys = [table.column_names[k] for k in parent.key]
            parent_keys = [parent.column_names[k] for k in parent.key]
            table.constraints.append(
                f"FOREIGN KEY ({names(child_keys)}) REFERENCES {q(parent.name)} ({names(parent_keys)}) ON DELETE CASCADE"
            )

    exclusive = {base: derived for base, derived in children.items() if len(derived) > 1}
    for base, group in exclusive.items():
        constrain_sibling_types(tables[base], [tables[name] for name in group])
    memberships = []
    for entity in sorted(model.abstract_entities):
        declaration = model.entities[entity]
        if declaration.get("BaseType") and declaration.tag.startswith(EDM):
            base = model.resolve(declaration.attrib["BaseType"])
            if base not in model.abstract_entities:
                raise ValueError(
                    f"{entity}: abstract entity cannot derive from concrete entity {base}"
                )
        subtypes = [tables[name] for name in children[entity]]
        memberships.extend(require_concrete_instance(model, tables[entity], subtypes, identifiers))
    return exclusive, memberships


def constrain_inherited_key_values(model: Model, tables: dict[str, Table]) -> None:
    """A key introduced on a subtype may use properties stored on keyless ancestors."""
    for entity, child in tables.items():
        if LOCAL_ID not in child.props or LOCAL_ID in child.key:
            continue
        for ancestor in list(model.lineage(entity))[:-1]:
            parent = tables[ancestor]
            inherited = [
                key for key in child.key if key != SET_COLUMN and key in parent.structural_paths
            ]
            if inherited:
                fields = [*parent.key, *inherited]
                target = names(parent.column_names[k] for k in fields)
                source = names(child.column_names[k] for k in fields)
                parent.references.update(inherited)
                unique = f"UNIQUE ({target})"
                if unique not in parent.constraints:
                    parent.constraints.append(unique)
                child.constraints.append(
                    f"FOREIGN KEY ({source}) REFERENCES {q(parent.name)} ({target})"
                )


def constrain_sibling_types(parent: Table, siblings: Sequence[Table]) -> None:
    """Index lookups across this base's direct subtype tables enforce one branch per key."""
    view = q("@subtypes/" + parent.name)
    tag = q("@type")
    parent_keys = [parent.column_names[k] for k in parent.key]
    branches = [
        f"SELECT {literal(table.name)}, {names(table.column_names[k] for k in parent.key)} FROM {q(table.name)}"
        for table in siblings
    ]
    # Stock SQLite allows at most 500 terms per compound SELECT. Nest large
    # groups while keeping UNION ALL, so each branch retains its PK lookup.
    union = "\nUNION ALL\n"
    while len(branches) > 500:
        branches = [
            f"SELECT * FROM ({union.join(branches[i:i+500])})" for i in range(0, len(branches), 500)
        ]
    parent.views.append(
        f"CREATE VIEW {view} ({tag}, {names(parent_keys)}) AS\n{union.join(branches)};"
    )

    for table in siblings:
        match = " AND ".join(
            f"branch.{q(parent.column_names[k])} = NEW.{q(table.column_names[k])}"
            for k in parent.key
        )
        conflict = f"SELECT 1 FROM {view} AS branch WHERE {match} AND branch.{tag} <> {literal(table.name)}"
        message = literal(
            f"{table.name}: entity key already belongs to a sibling type of {parent.name}"
        )
        keys = names(table.column_names[k] for k in parent.key)
        for action, event in (("insert", "INSERT"), ("update", "UPDATE OF " + keys)):
            trigger = q("@subtype/" + action + "/" + table.name)
            table.triggers.append(
                f"CREATE TRIGGER {trigger} AFTER {event} ON {q(table.name)} BEGIN\n"
                f"    SELECT RAISE(ABORT, {message}) WHERE EXISTS ({conflict});\nEND;"
            )


def add_key_reference(
    table: Table, prefix: str, target: Table, *, delete_links: bool = False
) -> list[tuple[str, str]]:
    """Add one column per target key component and return the child-to-parent column pairs."""
    pairs = []
    for key, prop in target.key.items():
        parent = target.column_names[key]
        child = prefix + "_" + parent
        table.props[child] = reference_property(prop)
        table.references.add(child)
        pairs.append((child, parent))
    fields = names(child for child, _ in pairs)
    parents = names(parent for _, parent in pairs)
    clause = f"FOREIGN KEY ({fields}) REFERENCES {q(target.name)} ({parents})"
    table.constraints.append(clause + (" ON DELETE CASCADE" if delete_links else ""))
    return pairs


def build_link_table(
    table_name: str, principal: Table, dependent: Table, actions: Mapping[str, str]
) -> tuple[Table, dict[str, list[tuple[str, str]]]]:
    """Store a many-to-many association with a key reference to each endpoint."""
    bridge = Table(table_name, {}, {})
    link_columns = {}
    for role, prefix, target in [
        ("principal", "source", principal),
        ("dependent", "target", dependent),
    ]:
        action = actions.get(role)
        # A reset affects only the association. An unspecified inverse permits
        # cleanup when the opposite end explicitly cascades to this entity.
        detach = action in ("SetNull", "SetDefault") or (
            action is None and "Cascade" in actions.values()
        )
        link_columns[role] = add_key_reference(bridge, prefix, target, delete_links=detach)
    bridge.key.update(bridge.props)
    bridge.required.update(bridge.key)
    return bridge, link_columns


def build_singleton_binding(name: str, target: Table, nullable: bool) -> tuple[Table, dict]:
    """Create the one-slot table that binds a singleton to an entity identity."""
    slot = Element("Property", Name="@slot", Type="Edm.Int32", Nullable="false", DefaultValue="1")
    table = Table(name, {"@slot": slot}, {"@slot": slot})
    table.constraints.append('CHECK ("@slot" = 1)')
    pairs = add_key_reference(table, "target", target)
    fields = [child for child, _ in pairs]
    if not nullable:
        table.required.update(fields)
    elif len(fields) > 1:
        empty = " AND ".join(f"{q(col)} IS NULL" for col in fields)
        full = " AND ".join(f"{q(col)} IS NOT NULL" for col in fields)
        table.constraints.append(f"CHECK (({empty}) OR ({full}))")
    return table, {"table": name, "slot_column": "@slot", "key_columns": pairs}


def build_singleton_tables(
    containers: dict, tables: dict[str, Table], table_names: SqlNames
) -> list[Table]:
    """Share one binding table across inherited occurrences of the same singleton."""
    bindings = {}
    result = []
    for container in containers.values():
        for resource in container["resources"].values():
            if resource["kind"] != "Singleton":
                continue
            declaration = resource["declaration"]
            if declaration not in bindings:
                name = table_names.table("@singleton/" + declaration)
                table, bindings[declaration] = build_singleton_binding(
                    name, tables[resource["entity_type"]], resource["nullable"]
                )
                result.append(table)
            resource["singleton_binding"] = bindings[declaration]
    return result


def constrain_present_owner(
    child: Table, owner: Table, pairs: list[tuple[str, str]], guard: str
) -> None:
    """Require each linked owner key to identify a present complex value at this path."""
    present = presence_column(child, None)
    parent_key = names([*(target for _, target in pairs), guard])
    unique = f"UNIQUE ({parent_key})"
    if unique not in owner.constraints:
        owner.constraints.append(unique)
    child_key = names([*(source for source, _ in pairs), present])
    child.constraints.append(f"FOREIGN KEY ({child_key}) REFERENCES {q(owner.name)} ({parent_key})")


def inheritance_joins(
    model: Model, tables: dict[str, Table], owner: str, endpoint: str
) -> list[dict]:
    """Follow the physical parent keys from an ancestor table to a particular subtype."""
    if owner == endpoint or owner not in model.entities or endpoint not in model.entities:
        return []
    lineage = list(model.lineage(owner))
    if endpoint not in lineage:
        return []
    joins = []
    for base, subtype in pairwise(lineage[lineage.index(endpoint) :]):
        parent, child = tables[base], tables[subtype]
        joins.append(
            {
                "table": child.name,
                "parent_table": parent.name,
                "columns": [
                    (child.column_names[key], parent.column_names[key]) for key in parent.key
                ],
            }
        )
    return joins


def map_choice_storage(
    model: Model, tables: dict[str, Table], entities: dict[str, MappingReport], report: dict
) -> None:
    """Locate captured Choice fields and identify columns that cannot supply lookup codes."""
    storage: dict[str, dict] = {}
    unmapped = {}
    for entity, choices in report["fields"].items():
        missing = set(choices)
        if entity in entities:
            for owner in reversed(tuple(model.lineage(entity))):
                properties = entities[owner]["properties"]
                for field in sorted(missing.intersection(properties)):
                    prop = properties[field]
                    location = {
                        "table": tables[owner].name,
                        "column": prop["column"],
                        "joins": inheritance_joins(model, tables, entity, owner),
                    }
                    expected = choice_storage_type(choices[field]["kind"])
                    if prop["sqlite_type"] != expected:
                        location["type_mismatch"] = {
                            "expected": expected,
                            "actual": prop["sqlite_type"],
                        }
                    storage.setdefault(entity, {})[field] = location
                    missing.remove(field)
        if missing:
            unmapped[entity] = sorted(missing)
    report["storage"] = storage
    if unmapped:
        report["unmapped_fields"] = unmapped


def map_relationships(
    model: Model,
    tables: dict[str, Table],
    relations: Iterable[Relation],
    bindings: dict,
    table_names: SqlNames,
    complex_locations: dict[str, complex_navigations.ComplexNavigation] | None = None,
) -> tuple[list[Table], list[dict]]:
    """Install foreign keys or link tables and record their physical column pairs."""
    mappings = []
    bridges = []
    uses: Counter[tuple[str, str]] = Counter()
    reset_triggers = SqlNames()
    # Joined tables repeat the declared key. Count references to the same EDM
    # property together, regardless of which subtype exposes it.
    key_owners: dict[str, str] = {}

    def property_id(entity: str, path: str) -> tuple[str, str]:
        """Identify inherited keys by their declaring type when counting shared fields."""
        if path not in tables[entity].key or entity not in model.entities:
            return entity, path
        if entity not in key_owners:
            key_owners[entity] = next(
                (
                    base
                    for base in model.lineage(entity)
                    if edm_child(model.entities[base], "Key") is not None
                ),
                entity,
            )
        return key_owners[entity], path

    for rel in relations:
        properties: set[tuple[str, str]] = set()
        for child, parent in rel.equalities():
            for entity, property_path in (
                (rel.dependent.type, child),
                (rel.principal.type, parent),
            ):
                if entity in tables:
                    properties.update(
                        property_id(entity, path)
                        for path in constraint_paths(tables[entity], property_path)
                    )
        uses.update(properties)
    for rel in relations:
        principal, dependent = rel.storage_ends()
        pairs = rel.pairs
        if principal.type not in tables or dependent.type not in tables:
            raise ValueError(f"{rel.name}: unresolved relationship end")
        principal_table, dependent_table = tables[principal.type], tables[dependent.type]
        entry: MappingReport = {
            "id": rel.name,
            "principal": principal.type,
            "dependent": dependent.type,
            "mapping": "declared" if pairs else "inferred",
        }
        entry["multiplicities"] = [principal.multiplicity, dependent.multiplicity]
        if rel.self_partner:
            entry["self_partner"] = True
        entry["navigation_sources"] = {}
        for path, source in rel.navigation_sources.items():
            role = "principal" if source is principal else "dependent"
            entry["navigation_sources"][path] = None if source is None else role
            if source is not None:
                joins = inheritance_joins(model, tables, path.rpartition(".")[0], source.type)
                if joins:
                    entry.setdefault("navigation_source_joins", {})[path] = joins
        if rel.on_delete is not None:
            entry["on_delete"] = str(rel.on_delete)
        set_bindings = bindings.get(rel.name, {})
        if set_bindings:
            entry["set_bindings"] = {
                role: {source: sorted(targets) for source, targets in origins.items()}
                for role, origins in set_bindings.items()
            }
        mappings.append(entry)
        location = complex_locations.get(rel.name) if complex_locations else None
        guard = location.guard if location else None
        if not pairs and principal.multiplicity == dependent.multiplicity == "*":
            actions = dict(rel.link_delete_actions)
            if rel.on_delete is not None:
                if "principal" in actions and actions["principal"] != rel.on_delete:
                    raise ValueError(f"{rel.name}: conflicting delete actions at the principal end")
                actions["principal"] = rel.on_delete
            link_name = table_names.table("link_" + rel.name)
            bridge, entry["link_columns"] = build_link_table(
                link_name, principal_table, dependent_table, actions
            )
            if guard and location:
                role = entry["navigation_sources"][location.source_name]
                constrain_present_owner(bridge, location.owner, entry["link_columns"][role], guard)
            if actions:
                entry["link_delete_actions"] = {
                    role: str(action) for role, action in actions.items()
                }
            ends = {"principal": principal.type, "dependent": dependent.type}
            for role, action in actions.items():
                if action in ("Cascade", "None"):
                    other = "dependent" if role == "principal" else "principal"
                    install_link_delete_action(
                        model,
                        tables,
                        ends[role],
                        ends[other],
                        bridge.name,
                        entry["link_columns"][role],
                        entry["link_columns"][other],
                        action,
                        reset_triggers,
                    )
            scopes = {
                role: next((col for col, key in columns if key == SET_COLUMN), None)
                for role, columns in entry["link_columns"].items()
            }
            if location and location.owner_scope:
                source_role = entry["navigation_sources"][location.source_name]
                scopes[source_role] = next(
                    col
                    for col, key in entry["link_columns"][source_role]
                    if key == location.owner_scope
                )
            constrain_bound_sets(bridge, set_bindings, scopes)
            bridges.append(bridge)
            entry["link_table"] = bridge.name
            continue
        pairs, values, inferred = relationship_fields(model, rel, principal_table, dependent_table)
        child_fields = [child for child, _ in pairs]
        parent_fields = [parent for _, parent in pairs]
        if rel.pairs and any(p != SET_COLUMN for _, p in inferred):
            entry["inferred_key_columns"] = [dependent_table.column_names[c] for c, _ in inferred]
        child_columns = [dependent_table.column_names[k] for k in child_fields]
        parent_columns = [principal_table.column_names[k] for k in parent_fields]
        source_guard = (
            guard
            if location and rel.navigation_sources[location.source_name] is dependent
            else None
        )
        inherited_fields = (
            location.inherited_constraint_fields if location and source_guard else frozenset()
        )
        conditional_guard = source_guard if inherited_fields else None
        reference_columns = child_columns.copy()
        if conditional_guard and inherited_fields.intersection(child_fields):
            reference_columns[0] = guarded_reference_column(
                dependent_table, rel.name, child_columns[0], conditional_guard
            )
            entry["foreign_key_columns"] = list(zip(reference_columns, parent_columns))
        if values:
            entry["value_constraints"] = constrain_related_values(
                model, principal_table, dependent_table, pairs, values, reference_columns
            )
        shared = {
            child
            for child, _ in [*pairs, *values]
            if any(
                uses[property_id(dependent.type, path)] > 1
                for path in constraint_paths(dependent_table, child)
            )
        }
        if shared:
            entry["shared_dependent_properties"] = sorted(shared)
        dependent_table.references.update(child_fields)
        scoped_target = SET_COLUMN in parent_fields
        if scoped_target and principal.multiplicity != "1":
            scope_column = child_columns[parent_fields.index(SET_COLUMN)]
            present = " AND ".join(
                f"{q(col)} IS NOT NULL"
                for col, parent in zip(child_columns, parent_fields)
                if parent != SET_COLUMN
            )
            check = f"({q(scope_column)} IS NOT NULL) = ({present})"
            if conditional_guard:
                check = f"NOT {q(conditional_guard)} OR ({check})"
            dependent_table.constraints.append(f"CHECK ({check})")
        if source_guard:
            absent = " AND ".join(
                f"{q(col)} IS NULL"
                for field, col in zip(child_fields, child_columns, strict=True)
                if field not in inherited_fields
            )
            if absent:
                dependent_table.constraints.append(f"CHECK ({q(source_guard)} OR ({absent}))")
        if principal.multiplicity == "1":
            if source_guard:
                # A required navigation is required only while its enclosing value exists.
                present = " AND ".join(f"{q(col)} IS NOT NULL" for col in child_columns)
                dependent_table.constraints.append(f"CHECK (NOT {q(source_guard)} OR ({present}))")
            else:
                dependent_table.required.update(child_fields)
        # For a scope and a single key, the scope check already requires
        # both columns to be present together or absent together.
        elif len(child_fields) > 1 and not (scoped_target and len(child_fields) == 2):
            exclusive = [child for child in child_fields if child not in shared]
            if exclusive and all(
                dependent_table.props[c].get("Nullable") != "false" for c in exclusive
            ):
                absent = " AND ".join(
                    f"{q(dependent_table.column_names[c])} IS NULL" for c in exclusive
                )
                present = " AND ".join(f"{q(col)} IS NOT NULL" for col in child_columns)
                applies = f"NOT {q(conditional_guard)} OR " if conditional_guard else ""
                dependent_table.constraints.append(f"CHECK ({applies}({absent}) OR ({present}))")
        if location and guard and rel.navigation_sources[location.source_name] is principal:
            constrain_present_owner(
                dependent_table, principal_table, list(zip(child_columns, parent_columns)), guard
            )
        if SET_COLUMN in principal_table.key or SET_COLUMN in dependent_table.key:
            scopes = {
                "principal": dict(zip(parent_fields, child_columns)).get(SET_COLUMN),
                "dependent": dependent_table.column_names.get(SET_COLUMN),
            }
            if location and rel.navigation_sources[location.source_name] is dependent:
                scopes["dependent"] = location.owner_scope
            absent = " OR ".join(f"{q(col)} IS NULL" for col in child_columns)
            constrain_bound_sets(dependent_table, set_bindings, scopes, absent)
        clause = f"FOREIGN KEY ({names(reference_columns)}) REFERENCES {q(principal_table.name)} ({names(parent_columns)})"
        if rel.on_delete:
            sql_actions = {
                "Cascade": "CASCADE",
                "None": "NO ACTION",
                "SetNull": "SET NULL",
                "SetDefault": "SET DEFAULT",
            }
            sql_action = sql_actions[rel.on_delete]
            if (
                rel.on_delete == "Cascade"
                and dependent.type in model.entities
                and model.entities[dependent.type].get("BaseType")
            ):
                install_entity_cascade(
                    model,
                    tables,
                    principal_table,
                    dependent.type,
                    list(zip(child_columns, parent_columns, strict=True)),
                    reset_triggers,
                    rel.name,
                )
                entry["cascade_root_table"] = tables[next(model.lineage(dependent.type))].name
                sql_action = "NO ACTION"
            if rel.on_delete in ("SetNull", "SetDefault") and install_delete_reset(
                model,
                rel,
                principal_table,
                dependent_table,
                pairs,
                shared,
                values,
                reset_triggers,
            ):
                sql_action = "NO ACTION"
            clause += " ON DELETE " + sql_action
        shared_targets = set()
        if rel.on_dependent_delete is not None or rel.partner_pairs:
            shared_targets = {
                field
                for _, field in rel.equalities()
                if any(
                    uses[property_id(principal.type, path)] > 1
                    for path in constraint_paths(principal_table, field)
                )
            }
            if shared_targets:
                entry["shared_principal_properties"] = sorted(shared_targets)
        if rel.on_dependent_delete is not None:
            entry["on_dependent_delete"] = str(rel.on_dependent_delete)
            install_dependent_delete(
                model,
                tables,
                rel,
                pairs,
                shared_targets,
                tables[key_owners.get(principal.type, principal.type)],
                reset_triggers,
                reference_columns,
            )
        dependent_table.constraints.append(clause)
        if dependent.multiplicity != "*" and set(child_fields) != set(dependent_table.key):
            dependent_table.constraints.append(f"UNIQUE ({names(child_columns)})")
        if rel.partner_pairs:
            entry["partner_constraints"] = rel.partner_pairs
        if rel.self_partner:
            entry["inverse_sql_columns"] = require_reciprocal_reference(
                dependent_table, child_columns, parent_columns
            )
        elif rel.partner_pairs:
            partner_guard = (
                guard
                if location and rel.navigation_sources[location.source_name] is principal
                else None
            )
            inverse_columns = require_partner_reference(
                rel, principal_table, dependent_table, pairs, partner_guard, shared_targets
            )
            if inverse_columns:
                entry["inverse_sql_columns"] = inverse_columns
        entry["sql_columns"] = list(zip(child_columns, parent_columns))
        entry["columns"] = pairs

    return bridges, mappings


def type_definition_mapping(model: Model, tables: Iterable[Table]) -> MappingReport:
    """Index scalar columns and expanded point members by their named CSDL type."""
    definitions: MappingReport = {
        name: {
            "underlying_type": definition.underlying_type.edm_name,
            "facets": definition.facets.copy(),
            "columns": [],
        }
        for name, definition in model.type_definitions.items()
    }
    for table in tables:
        points = {
            value["property"]: model.resolve(value["type"])
            for value in table.structured_values
            if "srid" in value
        }
        for path, prop in table.props.items():
            parent, _, member = path.rpartition("/")
            type_name = points.get(parent) or model.resolve(prop.attrib["Type"])
            if type_name in definitions:
                location = {"table": table.name, "column": table.column_names.get(path, path)}
                if parent in points:
                    location["member"] = member
                definitions[type_name]["columns"].append(location)
    return definitions


def render_schema(
    model: Model,
    tables: dict[str, Table],
    bridges: Sequence[Table],
    identifiers: SqlNames,
    *,
    recursive_deletes: bool,
    profile: SQLiteProfile | None,
    supplemental_ddl: Sequence[str],
    collection_mappings: Mapping[str, dict],
    coverage_columns: dict[StorageTarget, ColumnEvidence],
) -> tuple[str, dict, dict, dict, dict[str, int]]:
    """Render executable DDL and collect the storage metadata used by recipe consumers."""
    entities: dict[str, MappingReport] = {}
    default_columns: dict[str, tuple[str, str]] = {}
    member_defaults: dict[str, dict[str, MappingReport]] = {}
    enums, enum_ddl = enumeration_views(model.enums, identifiers)
    ddl = [
        "-- Generated from OData metadata. Execute on an empty database.\n-- Enable foreign_keys on every connection that writes data.\nPRAGMA foreign_keys = ON;",
        "BEGIN;",
    ]
    if recursive_deletes:
        ddl.insert(
            1,
            "-- Enable recursive_triggers on every writing connection.\nPRAGMA recursive_triggers = ON;",
        )
    all_tables = [*tables.values(), *bridges]
    triggers = [trigger for table in all_tables for trigger in table.triggers]
    for entity, table in [*tables.items(), *((None, b) for b in bridges)]:
        fields = []
        descriptors = []
        properties = {}
        collection = collection_mappings.get(table.name)
        for name, prop in table.props.items():
            required = name in table.required or (
                prop.get("Name") == name and prop.get("Nullable") == "false"
            )
            physical = table.column_names.get(name, name)
            descriptor = column(
                model,
                physical,
                prop,
                required,
                key_value=name in table.key or name in table.references,
            )
            if descriptor.ascii_only:
                triggers.extend(ascii_triggers(table.name, physical))
            guard = table.presence_guards.get(name)
            checks = allowed_values.column_checks(
                table.name, descriptor, table.allowed_values.get(name, ()), triggers
            )
            # An absent enclosing value has no member to validate. Probe any
            # declared default against the active member's full value domain.
            descriptor.checks.extend(checks)
            if descriptor.default is not None:
                default_columns.setdefault(descriptor.definition(), (table.name, physical))
            if guard and checks:
                descriptor.checks[-len(checks) :] = [
                    f"({q(guard)} = 0 OR {check})" for check in checks
                ]
            if profile:
                descriptors.append((descriptor, prop, guard is None))
            else:
                fields.append(descriptor.definition(include_default=guard is None))
            coverage_columns[table.name, physical] = ColumnEvidence(
                required=descriptor.required,
                conditional_required=physical in table.required_when_present,
                default=descriptor.default is not None and guard is None,
                conditional_default=descriptor.default is not None and guard is not None,
                checks=bool(descriptor.checks),
                key_codec=descriptor.key_codec,
            )
            if descriptor.default is not None and guard is not None:
                value = descriptor.default
                member_defaults.setdefault(table.name, {})[physical] = {
                    "property": name,
                    "presence_column": guard,
                    "value": {"hex": value.hex()} if isinstance(value, bytes) else value,
                }
            type_name = model.resolve(prop.attrib["Type"])
            if type_name in enums:
                enums[type_name]["columns"].append({"table": table.name, "column": physical})
            if name not in (SET_COLUMN, LOCAL_ID):
                properties[name] = {
                    "column": physical,
                    "type": prop.get("Type"),
                    "sqlite_type": descriptor.sql_type,
                    "facets": prop.attrib,
                    "required": required,
                    "notes": descriptor.notes,
                    "storage": descriptor.storage,
                }
                annotation = (
                    "{http://schemas.microsoft.com/ado/2009/02/edm/annotation}StoreGeneratedPattern"
                )
                if annotation in prop.attrib:
                    properties[name]["store_generated_pattern"] = prop.attrib[annotation]
                if descriptor.key_codec:
                    properties[name]["key_codec"] = descriptor.key_codec
                if guard is not None:
                    properties[name]["presence_column"] = guard
                    properties[name]["required_when_present"] = (
                        physical in table.required_when_present
                    )
                if definition := model.type_definitions.get(type_name):
                    properties[name]["type_definition"] = type_name
                    properties[name]["underlying_type"] = definition.underlying_type.edm_name
                    properties[name]["value_facets"] = {
                        key: value
                        for key, value in descriptor.facets.items()
                        if key in VALUE_FACETS
                    }
                elif type_name in enums:
                    properties[name]["enumeration"] = type_name
                    properties[name]["underlying_type"] = enums[type_name]["underlying_type"]
        if collection is not None:
            item_properties = {
                path: field
                for path, field in properties.items()
                if path == "value" or path.startswith("value/")
            }
            collection["item_properties"] = item_properties
            notes = {
                path: field["notes"] for path, field in item_properties.items() if field["notes"]
            }
            if notes:
                collection["column_notes"] = notes
        strict_table = True
        if profile:
            fields, strict_table = profile.declarations(
                table.name, descriptors, generated=bool(table.comparison_columns)
            )
        fields.extend(table.comparison_columns.values())
        fields.append(f"PRIMARY KEY ({names([table.column_names.get(k, k) for k in table.key])})")
        fields.extend(table.constraints)
        ddl.append(
            f"CREATE TABLE {q(table.name)} (\n    "
            + ",\n    ".join(fields)
            + ("\n) STRICT, WITHOUT ROWID;" if strict_table else "\n) WITHOUT ROWID;")
        )
        if entity:
            entities[entity] = {
                "table": table.name,
                "base_type": model.entities[entity].get("BaseType"),
                "key": [k for k in table.key if k not in (SET_COLUMN, LOCAL_ID)],
                "properties": properties,
            }
            if entity in model.open_types:
                entities[entity]["open_type"] = True
            if entity in model.abstract_entities:
                entities[entity]["abstract"] = True
            if LOCAL_ID in table.props:
                entities[entity]["local_identity_column"] = table.column_names[LOCAL_ID]
            if SET_COLUMN in table.key:
                entities[entity]["set_column"] = SET_COLUMN
            entities[entity]["write_tables"] = [tables[base].name for base in model.lineage(entity)]
            if table.key_aliases:
                entities[entity]["key_aliases"] = table.key_aliases
    ddl.extend(index for table in all_tables for index in table.indexes)
    ddl.extend(view for table in all_tables for view in table.views)
    ddl.extend(enum_ddl)
    ddl.extend(supplemental_ddl)
    ddl.extend(triggers)
    sql = "\n\n".join([*ddl, "COMMIT;"]) + "\n"
    sqlite_counts = verify_schema(sql, all_tables, default_columns)
    return sql, entities, enums, member_defaults, sqlite_counts


def verify_schema(
    sql: str, tables: Iterable[Table], default_columns: Mapping[str, tuple[str, str]]
) -> dict[str, int]:
    """Verify the DDL and count its physical tables and foreign key constraints."""
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(sql)
        if violation := db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(f"Foreign key verification failed: {violation}")
        for table in tables:
            actual = [r[1] for r in db.execute(f"PRAGMA table_info({q(table.name)})")]
            if actual != [table.column_names.get(k, k) for k in table.props]:
                raise ValueError(f"Column readback mismatch for {table.name}")
        # SQLite accepts DDL with a default that violates the column's own CHECK.
        # Isolate each default so unrelated required columns and FKs cannot mask it.
        for definition, (table_name, column_name) in default_columns.items():
            db.execute(f"CREATE TEMP TABLE default_probe ({definition}) STRICT")
            try:
                db.execute("INSERT INTO temp.default_probe DEFAULT VALUES")
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"{table_name}.{column_name}: DefaultValue violates the column constraints"
                ) from exc
            db.execute("DROP TABLE temp.default_probe")
        table_names = db.execute(
            "SELECT name FROM main.sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        ).fetchall()
        # Each foreign key has one seq=0 row, including a key spanning multiple columns.
        foreign_keys = sum(
            row[1] == 0
            for (name,) in table_names
            for row in db.execute(f"PRAGMA main.foreign_key_list({q(name)})")
        )
        return {"sqlite_tables": len(table_names), "sqlite_foreign_keys": foreign_keys}
    finally:
        db.close()


def compile_model(
    model: Model,
    relations: Iterable[Relation],
    *,
    open_properties: Iterable[tuple[str, str, str]] = (),
    choices: dict | None = None,
    strict: bool = False,
    profile: SQLiteProfile | None = None,
) -> tuple[str, MappingReport]:
    """Compile a resolved model into verified SQLite DDL and its logical-to-physical mapping."""
    for owner, declaration in model.elements.items():
        if declaration in model.type_versions:
            for prop in declaration.findall(EDM + "Property"):
                model.validate_property_type(
                    owner + "/" + prop.attrib["Name"],
                    prop,
                    version=model.type_versions[declaration],
                )
    relations = list(relations)
    table_names = SqlNames()
    tables = build_tables(model, table_names)
    tags, nested_order = collection_tags(model)
    containers, shared, singleton_scopes = resource_mapping(model, tables, tags)
    alternate = list(alternate_keys.declarations(model, containers))
    # Alternate keys identify a row within a collection, including origins
    # reached through navigation outside the named sets.
    scoped = {
        next(model.lineage(key.entity))
        for key in alternate
        if not key.navigation and key.qualifier is None
    }
    # Each owner's containment navigation identifies its own implicit entity set.
    # Scope the whole target hierarchy so inbound references carry that identity too.
    scoped.update(next(model.lineage(target)) for target in set(model.containment_targets.values()))
    exclusive_subtypes, memberships = configure_storage_keys(
        model, tables, containers, shared.keys() | singleton_scopes.keys() | scoped, table_names
    )
    resolved_bindings: list[ResolvedBinding] = []
    bindings = direct_set_bindings(model, containers, relations, resolved_bindings)
    subtype_members: dict[str, dict[str, dict[tuple[str, str], Element]]] = {}
    for resolved in resolved_bindings:
        for typ, step in zip(resolved.source.source_types, resolved.source.steps, strict=True):
            if not step.subtype_properties:
                continue
            root_property = step.storage_path.split("/", 1)[0]
            root_type = next(
                owner for owner in model.lineage(typ) if root_property in tables[owner].props
            )
            for path, owner, prop in step.subtype_properties:
                subtype_members.setdefault(root_type, {}).setdefault(path, {})[
                    owner, prop.attrib["Name"]
                ] = prop
    collections: list[Table] = []
    structured: list[dict] = []
    for entity, table in tables.items():
        expand_properties(
            model,
            table,
            table_names,
            structured,
            collections,
            tags,
            nested_order=nested_order,
            path_tags=nested_order.get(entity),
            subtype_members=subtype_members.get(entity),
        )
        table.structural_paths.difference_update((SET_COLUMN, LOCAL_ID))
    constrain_inherited_key_values(model, tables)
    has_complex_navigations = any(
        declaration.tag.endswith("}ComplexType")
        and edm_child(declaration, "NavigationProperty") is not None
        for declaration in model.elements.values()
    )
    locations = {}
    paired_locations = {
        path: relation
        for relation in relations
        for path in relation.navigation_sources
        if "/" in path
    }
    relationship_tables = dict(tables)
    if has_complex_navigations:
        if model.containment_targets:
            complex_navigations.validate_collection_types(model)
        # Projected complex values also introduce navigation occurrences. Include their
        # field uses when deciding whether a delete action can reset a shared property.
        projections = project_open_properties(
            model, tables, open_properties, table_names, structured, collections, tags, nested_order
        )
        for child in collections:
            relationship_tables["@collection/" + child.name] = child
        relation_names = SqlNames(rel.name for rel in relations)
        for navigation in complex_navigations.locations(
            model,
            relationship_tables,
            structured,
            relation_names,
            paired_locations,
            resolved_bindings,
        ):
            locations[navigation.relation.name] = navigation
        unmatched = paired_locations.keys() - {
            location.source_name for location in locations.values()
        }
        if unmatched:
            raise ValueError(f"No complex storage location for partner {min(unmatched)}")
        for label, role, origin, target in complex_navigations.named_set_pairs(
            model, containers, locations
        ):
            bindings[label][role][origin].add(target)
    all_relations = [
        *relations,
        *(loc.relation for loc in locations.values() if loc.source_name not in paired_locations),
    ]
    bridges, all_relationships = map_relationships(
        model, relationship_tables, all_relations, bindings, table_names, locations
    )
    cardinality_tables = []
    cascade_snapshots = []
    edge_tables = {table.name: table for table in bridges}
    for relation, entry in zip(all_relations, all_relationships, strict=True):
        for path in sorted(
            relation.subtype_cardinality.keys() | relation.subtype_delete_actions.keys()
        ):
            role = entry["navigation_sources"][path]
            endpoint = tables[entry[role]]
            owner = path.rpartition(".")[0]
            lineage = [tables[name] for name in reversed(tuple(model.lineage(owner)))]
            if "link_table" in entry:
                edge = edge_tables[entry["link_table"]]
                columns = entry["link_columns"][role]
            else:
                edge = tables[entry["dependent"]]
                columns = entry["sql_columns"]
            if limit := relation.subtype_cardinality.get(path):
                witness, rule = install_cardinality(
                    path, limit, lineage, endpoint, edge, columns, table_names
                )
                cardinality_tables.append(witness)
                entry.setdefault("subtype_cardinality", {})[path] = rule
            if path in relation.subtype_delete_actions:
                cascade_snapshots.extend(
                    install_subtype_delete(
                        model,
                        relation,
                        path,
                        entry,
                        lineage,
                        endpoint,
                        edge,
                        columns,
                        tables,
                        table_names,
                    )
                )
    direct_ids = {relation.name for relation in relations}
    relationships = [rel for rel in all_relationships if rel["id"] in direct_ids]
    scope_tables, scope_mappings = containment_scopes(
        model,
        all_relationships,
        relationship_tables,
        containers,
        table_names,
        {loc.source_name: loc for loc in locations.values()},
    )
    singletons = build_singleton_tables(containers, tables, table_names)
    binding_guards, binding_ddl, enforced_paths = enforce_path_bindings(
        model,
        resolved_bindings,
        all_relationships,
        relationship_tables,
        bridges,
        scope_mappings,
        containers,
        table_names,
        [*scope_tables, *singletons],
        locations,
        structured,
    )
    alternate_key_ddl, alternate_report = alternate_keys.install_alternate_keys(
        model, tables, alternate, table_names
    )
    recursive_deletes = bool(binding_guards) or any(
        table.requires_recursive_triggers for table in relationship_tables.values()
    )
    streams, media, missing_has_stream = media_storage(model, tables, table_names)
    if not has_complex_navigations:
        projections = project_open_properties(
            model, tables, open_properties, table_names, structured, collections, tags, nested_order
        )
    auxiliary = [
        *scope_tables,
        *binding_guards,
        *bridges,
        *collections,
        *singletons,
        *memberships,
        *streams,
        *cardinality_tables,
        *cascade_snapshots,
    ]
    domains = allowed_values.mapping(model, containers, [*tables.values(), *collections])
    choice_ddl, choice_report = choice_tables(choices or {}, table_names)
    coverage_columns: dict[StorageTarget, ColumnEvidence] = {}
    sql, entities, enums, member_defaults, sqlite_counts = render_schema(
        model,
        tables,
        auxiliary,
        table_names,
        recursive_deletes=recursive_deletes,
        profile=profile,
        supplemental_ddl=[*alternate_key_ddl, *choice_ddl, *binding_ddl],
        collection_mappings={entry["collection_table"]: entry for entry in structured},
        coverage_columns=coverage_columns,
    )
    for name, stream in media.items():
        entities[name]["media_stream"] = stream
    inverse_checks = []
    if any("inverse_sql_columns" in relation for relation in all_relationships):
        inverse_checks.append(
            "Inverse references listed in inverse_sql_columns are checked at commit."
        )
    if cardinality_tables:
        inverse_checks.append(
            "Scalar subtype navigations listed in subtype_cardinality are checked at commit."
        )
    minimum_counts = (
        "Other minimum dependent counts require application validation."
        if inverse_checks
        else "Minimum dependent counts per principal require application validation."
    )
    report: MappingReport = {
        "entities": entities,
        "relationships": relationships,
        "conventions": [
            "Entity type names identify tables. Namespace qualification disambiguates duplicate names.",
            "Joined inheritance: a derived row shares its primary key with a required base row; inherited properties live on the declaring table.",
            "Optional composite references with all-nullable fields use all-or-none nulls. Inferred foreign-key columns follow the relationship ID and target key name.",
            "Dynamic properties first seen in payloads require an explicit storage mapping.",
            "Consult the source metadata for operations, service behavior, computed values and annotations.",
            " ".join(
                ["Foreign keys enforce dependent references.", *inverse_checks, minimum_counts]
            ),
        ],
    }
    if choice_report:
        report["choices"] = choice_report
        map_choice_storage(model, tables, entities, choice_report)
    navigation_order = {
        f"{owner}/{navigation.attrib['Name']}": order_mapping(tags[navigation])
        for owner, declaration in model.elements.items()
        for navigation in declaration.findall(EDM + "NavigationProperty")
        if navigation in tags
    }
    if navigation_order:
        report["navigation_order"] = navigation_order
    report.update(domains)
    if projections:
        report["projected_properties"] = projections
    report["entity_containers"], report["shared_entity_set_keys"] = containers, shared
    if enforced_paths:
        report["path_binding_enforcement"] = enforced_paths
    verified_paths = {(item["resource"], item["declared_path"]) for item in enforced_paths}
    path_coverage: dict[tuple[str, str], dict] = {}
    for binding in resolved_bindings:
        if "/" not in binding.source.path and binding.destination is not None:
            continue
        key = binding.resource["declaration"], binding.declared_path
        enforced = key in verified_paths
        path_coverage[key] = {
            "kind": "binding",
            "target": "/".join(key),
            "feature": "target_origin",
            "value": binding.target_path,
            "status": "sqlite_enforced" if enforced else "application_required",
            "reason": (
                "SQLite checks the most specific representable binding at commit."
                if enforced
                else "Apply this navigation binding when loading the related row."
            ),
            "targets": [],
        }
    report["required_pragmas"] = {"foreign_keys": 1}
    if recursive_deletes:
        report["required_pragmas"]["recursive_triggers"] = 1
    if alternate_report:
        report["alternate_keys"] = alternate_report
    if model.containment_targets:
        report["containment_targets"] = {
            path: {"entity_type": target, "table": tables[target].name, "set_column": SET_COLUMN}
            for path, target in model.containment_targets.items()
        }
        for path in model.containment_targets.keys() & scope_mappings.keys():
            report["containment_targets"][path]["scope_binding"] = scope_mappings[path]
    for rel in all_relationships:
        location = locations.get(rel["id"])
        if location is None:
            continue
        if location.declaration in model.containment_targets:
            target_report = report["containment_targets"][location.declaration]
        else:
            entity = location.target_type
            target_report = report.setdefault("complex_navigations", {}).setdefault(
                location.declaration, {"entity_type": entity, "table": tables[entity].name}
            )
        target_report.setdefault("locations", []).append(
            location.mapping(rel, scope_mappings.get(location.source_name))
        )
    if singleton_scopes:
        report["singleton_key_scopes"] = singleton_scopes
    if exclusive_subtypes:
        report["exclusive_subtypes"] = exclusive_subtypes
    if model.type_definitions:
        report["type_definitions"] = type_definition_mapping(
            model, chain(tables.values(), auxiliary)
        )
    if enums:
        report["enumerations"] = enums
    if member_defaults:
        report["conditional_defaults"] = member_defaults
    missing_open_type = sorted(
        name
        for name in model.open_types
        if model.type_versions[model.elements[name]] == "4.01"
        and "OpenType" not in model.elements[name].attrib
    )
    if missing_open_type:
        report["missing_open_type"] = missing_open_type
    if model.collection_nullability_warnings:
        report["collection_nullability_warnings"] = model.collection_nullability_warnings
    if constraint_warnings := model.constraint_nullability_warnings():
        report["constraint_nullability_warnings"] = constraint_warnings
    if model.unresolved_includes:
        report["unresolved_includes"] = model.unresolved_includes
    if model.imported_annotations:
        report["included_annotations"] = [
            {
                "source_document": item.source,
                "target": item.target,
                "term": item.term,
                "qualifier": item.qualifier,
            }
            for item in model.imported_annotations
        ]
    if model.unresolved_annotation_includes:
        report["unresolved_annotation_includes"] = model.unresolved_annotation_includes
    property_tables = [*tables.values(), *collections]
    collations = [
        {
            "table": table.name,
            "column": table.column_names.get(path, path),
            "source_collation": prop.attrib["Collation"],
            "sqlite_collation": "BINARY",
        }
        for table in [*tables.values(), *auxiliary]
        for path, prop in table.props.items()
        if "Collation" in prop.attrib
    ]
    if collations:
        report["application_collations"] = collations
    report["structured_properties"] = [
        value for t in property_tables for value in t.structured_values
    ]
    conditional_required = {
        t.name: t.required_when_present for t in property_tables if t.required_when_present
    }
    if conditional_required:
        report["required_when_present"] = conditional_required
    optional_when_present = {}
    for table in property_tables:
        optional = {
            table.column_names[path]: marker
            for path, marker in table.presence_guards.items()
            if table.column_names[path] not in table.required_when_present
        }
        if optional:
            optional_when_present[table.name] = optional
    if optional_when_present:
        report["optional_when_present"] = optional_when_present
    point_defaults = {t.name: t.point_defaults for t in property_tables if t.point_defaults}
    if point_defaults:
        report["point_defaults"] = point_defaults
    report["collections"] = structured
    for child, mapping in zip(collections, structured, strict=True):
        mapping["columns"] = child.column_names
    report["summary"] = {
        **sqlite_counts,
        "collection_tables": len(collections),
        "entity_tables": len(tables),
        "association_tables": len(bridges),
        "declared_properties": sum(
            len(edm_children(e, "Property")) for e in model.entities.values()
        ),
        "declared_relationships": sum(bool(r.pairs) for r in all_relations),
        "inferred_relationships": [r.name for r in all_relations if not r.pairs],
        "renamed_columns": [
            {"entity": entity, "property": name, "column": physical}
            for entity, table in tables.items()
            for name, physical in table.column_names.items()
            if name != physical
        ],
    }
    if cardinality_tables:
        report["summary"]["subtype_cardinality_tables"] = len(cardinality_tables)
    if locations:
        report["summary"]["complex_navigation_locations"] = len(locations)
    if missing_has_stream:
        report["missing_has_stream"] = missing_has_stream
    if streams:
        report["summary"]["media_stream_tables"] = len(streams)
    if singletons:
        report["summary"]["singleton_tables"] = len(singletons)
    declaration_targets: dict[str, list[StorageTarget]] = defaultdict(list)
    for entity, rows in PropertyMappings(model, report).entity_properties():
        path_targets: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
        for row in rows:
            path_targets[row.source].extend(row.targets)
            if row.declaration:
                declaration_targets[row.declaration].extend(row.targets)
        report["entities"][entity]["property_targets"] = {
            path: [{"object": name, "column": column} for name, column in dict.fromkeys(targets)]
            for path, targets in path_targets.items()
        }
    report["coverage"] = feature_coverage(
        model, report, declaration_targets, coverage_columns, path_coverage.values()
    )
    if strict:
        require_strict_coverage(model, report)
    report["source"] = source_report(model.source_inputs)
    report["storage_version"] = "1.0"
    return sql, report
