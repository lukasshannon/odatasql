"""Map named OData resources to the entity tables used to load their records."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.csdl import EntityContainer, EntitySet
from odatasql.schema.containers import container_members, inherited_members, navigation_bindings
from odatasql.schema.namespaces import edm_children
from odatasql.sqlite.model import Relation
from odatasql.sqlite.navigation.bindings import ResolvedBinding, direct_navigation_pairs
from odatasql.sqlite.storage.collection_order import CollectionTags, order_mapping
from odatasql.sqlite.storage.columns import literal, q

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model


# The @ character cannot occur in an OData structural property name.
SET_COLUMN = "@set"
LOCAL_ID = "@id"


def resource_mapping(
    model: Model, tables: dict[str, Table], tags: dict[Element, CollectionTags]
) -> tuple[dict, dict[str, list[str]], dict[str, list[str]]]:
    """Resolve inherited resource declarations and determine where entity keys need a resource scope."""
    containers = {}
    declarations = {}
    for schema in model.schemas:
        for element in edm_children(schema, "EntityContainer"):
            name = schema.attrib["Namespace"] + "." + element.attrib["Name"]
            container = EntityContainer.from_element(
                element, version=model.container_versions[name]
            )
            if name in containers:
                raise ValueError(f"Duplicate entity container: {name}")
            containers[name] = container
            declarations[name] = container_members(name, element)

    result = {}
    scopes = defaultdict(set)
    singletons = defaultdict(set)
    bases = {
        name: model.resolve(c.extends) if c.extends else None for name, c in containers.items()
    }
    for name, base in bases.items():
        if base and base not in containers:
            raise ValueError(f"{name}: unknown base container {base}")
    for name, base in bases.items():
        resources: dict[str, dict] = {}
        for owner, label, kind, element in inherited_members(name, bases, declarations):
            if kind not in ("EntitySet", "Singleton"):
                continue
            resource = containers[owner].resources[label]
            path = f"{owner}/{label}"
            type_name = resource.entity_type
            assert isinstance(type_name, str)  # XML declarations refer to types by name.
            entity = model.resolve(type_name)
            if entity not in tables:
                raise ValueError(f"{path}: unknown entity type {entity}")
            if LOCAL_ID in tables[entity].key and (
                kind == "EntitySet" or model.container_versions[owner] == "4.0"
            ):
                raise ValueError(f"{path}: {kind} requires an OData key on {entity}")
            lineage = list(model.lineage(entity))
            inherited = resources.get(label)
            if inherited and inherited["entity_type"] not in lineage[:-1]:
                raise ValueError(
                    f"{path}: incompatible resource override of {inherited['declaration']}"
                )
            origin = inherited["origin"] if inherited else path
            bindings = navigation_bindings(path, resource)
            resources[label] = {
                "kind": kind,
                "entity_type": entity,
                "table": tables[entity].name,
                "declaration": path,
                "origin": origin,
                "declared_navigation_bindings": bindings,
            }
            if isinstance(resource, EntitySet):
                scopes[lineage[0]].add(origin)
                if element in tags:
                    resources[label]["order"] = order_mapping(tags[element])
            else:
                resources[label]["nullable"] = resource.nullable
                singletons[lineage[0]].add(path)
        result[name] = {"extends": base, "resources": resources}

    shared_keys = {root: sorted(paths) for root, paths in scopes.items() if len(paths) > 1}
    # An independently addressed singleton can have the same OData key as an
    # entity in another resource. A singleton aliasing a known row uses that
    # row's existing origin in its binding instead.
    singleton_scopes = {
        root: sorted(paths | scopes[root])
        for root, paths in singletons.items()
        if len(paths | scopes[root]) > 1
    }
    return result, shared_keys, singleton_scopes


def association_set_origins(
    model: Model, relation: Relation, assoc_set: Element, container_name: str, containers: dict
) -> tuple[str, str]:
    """Resolve explicit legacy association ends and uniquely determined omissions."""
    explicit = {}
    for declaration in edm_children(assoc_set, "End"):
        entity_set = declaration.attrib["EntitySet"]
        role = declaration.get("Role", entity_set.rpartition(".")[2])
        if role not in relation.association_roles or role in explicit:
            raise ValueError(f"{relation.name}: invalid association set role {role}")
        explicit[role] = entity_set
    origins = {}
    principal, _ = relation.storage_ends()
    for role, end in relation.association_roles.items():
        prefix, _, label = explicit.get(role, "").rpartition(".")
        owner = container_name
        if prefix:
            namespace = container_name.rpartition(".")[0]
            owner = model.resolve(prefix) if "." in prefix else namespace + "." + prefix
        if owner not in containers:
            raise ValueError(f"{relation.name}: unknown entity container {owner}")
        resources = containers[owner]["resources"]
        candidates = {
            name: res["origin"]
            for name, res in resources.items()
            if res["kind"] == "EntitySet"
            and (
                res["entity_type"] in model.lineage(end.type)
                or end.type in model.lineage(res["entity_type"])
            )
        }
        if role in explicit:
            if label not in candidates:
                raise ValueError(
                    f"{relation.name}: incompatible association set end {role}/{label}"
                )
        elif len(candidates) == 1:
            (label,) = candidates
        else:
            raise ValueError(f"{relation.name}: cannot infer entity set for role {role}")
        origins["principal" if end is principal else "dependent"] = candidates[label]
    return origins["principal"], origins["dependent"]


def direct_set_bindings(
    model: Model,
    containers: dict,
    relations: Iterable[Relation],
    resolved: list[ResolvedBinding] | None = None,
) -> dict[str, dict[str, dict[str, set[str]]]]:
    """Index set pairs by relationship, navigation direction, and source identity."""
    bindings: dict[str, dict[str, dict[str, set[str]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(set))
    )
    navigation_roles = {}
    associations = {}
    for rel in relations:
        principal, _ = rel.storage_ends()
        if rel.association_roles:
            associations[rel.name] = rel
        for path, source_end in rel.navigation_sources.items():
            if source_end is not None:
                role = "principal" if source_end is principal else "dependent"
                navigation_roles[path] = (rel.name, role)
    for schema in model.schemas:
        for container in edm_children(schema, "EntityContainer"):
            name = schema.attrib["Namespace"] + "." + container.attrib["Name"]
            for assoc_set in edm_children(container, "AssociationSet"):
                association = model.resolve(assoc_set.attrib["Association"])
                if association not in associations:
                    raise ValueError(
                        f"{name}/{assoc_set.get('Name')}: unknown association {association}"
                    )
                principal_set, dependent_set = association_set_origins(
                    model, associations[association], assoc_set, name, containers
                )
                bindings[association]["principal"][principal_set].add(dependent_set)
                bindings[association]["dependent"][dependent_set].add(principal_set)
    for relation, role, source, target in direct_navigation_pairs(
        model, containers, navigation_roles, resolved
    ):
        bindings[relation][role][source].add(target)
    return bindings


def constrain_bound_sets(
    table: Table,
    bindings: dict[str, dict[str, set[str]]],
    scope_columns: dict[str, str | None],
    absent: str | None = None,
) -> None:
    """Apply directional resource bindings to a stored relationship or bridge row."""
    for role, origins in bindings.items():
        target_role = "principal" if role == "dependent" else "dependent"
        target = scope_columns[target_role]
        if target is None:
            continue
        source = scope_columns[role]
        for origin, targets in origins.items():
            conditions = [absent] if absent else []
            if source is not None:
                conditions.append(f"{q(source)} <> {literal(origin)}")
            allowed = ", ".join(literal(value) for value in sorted(targets))
            conditions.append(f"{q(target)} IN ({allowed})")
            table.constraints.append(f"CHECK ({' OR '.join(conditions)})")
