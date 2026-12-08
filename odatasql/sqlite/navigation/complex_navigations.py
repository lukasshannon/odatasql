"""Resolve navigations declared on complex values to concrete storage locations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from odatasql.schema.namespaces import edm_children
from odatasql.sqlite.model import End, Model, Relation, multiplicity, navigation_fields
from odatasql.sqlite.navigation.bindings import BindingPaths
from odatasql.sqlite.storage.identifiers import SqlNames
from odatasql.sqlite.storage.resources import SET_COLUMN
from odatasql.sqlite.storage.structured import subtype_presence

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.navigation.bindings import ResolvedBinding


@dataclass(frozen=True)
class ComplexNavigation:
    """One use of a declared navigation at a physical complex-property path."""

    declaration: str
    owner: Table
    path: str
    guard: str | None
    owner_scope: str | None
    target_type: str
    binding_source: tuple[str, str] | None
    relation: Relation
    source_name: str
    declaring_subtype: str | None
    inherited_constraint_fields: frozenset[str]

    def mapping(self, relationship: dict, binding: dict | None = None) -> dict:
        """Expose each FK in referencing-to-referenced order, including both sides of a link."""
        role = relationship["navigation_sources"][self.source_name]
        result: dict = {
            "owner_table": self.owner.name,
            "property": self.path,
            "presence_column": self.guard,
        }
        for navigation in relationship["navigation_sources"]:
            if navigation != self.source_name:
                result["partner"] = navigation
                result["relationship_id"] = relationship["id"]
        if "link_table" in relationship:
            other = "dependent" if role == "principal" else "principal"
            result.update(
                link_table=relationship["link_table"],
                owner_columns=relationship["link_columns"][role],
                target_columns=relationship["link_columns"][other],
            )
            if action := relationship.get("link_delete_actions", {}).get(role):
                result["on_delete"] = action
        else:
            result["foreign_key_on"] = "target" if role == "principal" else "owner"
            for key in (
                "sql_columns",
                "foreign_key_columns",
                "value_constraints",
                "inverse_sql_columns",
            ):
                if key in relationship:
                    result[key] = relationship[key]
            action_key = "on_delete" if role == "principal" else "on_dependent_delete"
            if action_key in relationship:
                result["on_delete"] = relationship[action_key]
        if self.declaring_subtype:
            result["declaring_subtype"] = self.declaring_subtype
        if self.binding_source:
            result["source_type"], result["source_path"] = self.binding_source
        if role in relationship.get("set_bindings", {}):
            result["set_bindings"] = relationship["set_bindings"][role]
        if binding is not None:
            result["scope_binding"] = binding
        return result


def validate_collection_types(model: Model) -> None:
    """OData 4.0 disallows complex collection items containing entities, even indirectly."""
    complex_types = {
        name: node for name, node in model.elements.items() if node.tag.endswith("}ComplexType")
    }
    owners: dict[str, list[str]] = defaultdict(list)
    collections = []
    for name, declaration in model.elements.items():
        if declaration not in model.type_versions:
            continue
        if name in complex_types and (base := declaration.get("BaseType")):
            owners[model.resolve(base)].append(name)
        for prop in edm_children(declaration, "Property"):
            raw = prop.attrib["Type"]
            item_type = model.resolve(raw.removeprefix("Collection(").removesuffix(")"))
            if item_type not in complex_types:
                continue
            if name in complex_types:
                owners[item_type].append(name)
            if raw.startswith("Collection(") and model.type_versions[declaration] == "4.0":
                collections.append((name + "/" + prop.attrib["Name"], item_type))
    pending = [path.rsplit(".", 1)[0] for path in model.containment_targets]
    containing = set(pending)
    while pending:
        for owner in owners.get(pending.pop(), ()):
            if owner not in containing:
                containing.add(owner)
                pending.append(owner)
    for path, item_type in collections:
        if item_type in containing:
            raise ValueError(
                f"{path}: OData 4.0 forbids a complex collection item with containment"
            )


def member_source(prefix: tuple[str, str] | None, path: str) -> tuple[str, str] | None:
    """Convert an item table's local value path into the containing entity's CSDL path."""
    if prefix is None or "@dynamic/" in path:
        return None
    entity, collection = prefix
    if collection:
        path = collection + "/" + path.removeprefix("value/")
    return entity, path


def named_set_pairs(
    model: Model, containers: dict, locations: dict[str, ComplexNavigation]
) -> Iterator[tuple[str, str, str, str]]:
    """Apply plain complex-property bindings common to every view of the same source set."""
    resources = {
        container + "/" + name: resource
        for container, definition in containers.items()
        for name, resource in definition["resources"].items()
    }
    views = defaultdict(list)
    for resource in resources.values():
        if resource["kind"] != "EntitySet":
            continue
        paths = resource.get("path_bindings", {})
        specialized = {
            "/".join(segment for segment in path.split("/") if "." not in segment)
            for path in paths
            if "." in path
        }
        destinations = {}
        for path, binding in paths.items():
            target = resources.get(binding["target"])
            if (
                target
                and target["kind"] == "EntitySet"
                and "." not in path
                and path not in specialized
            ):
                destinations[path] = target["origin"]
        views[resource["origin"]].append((resource["entity_type"], destinations))
    ancestry = {typ: set(model.lineage(typ)) for typ in model.entities}
    for label, loc in locations.items():
        if not loc.binding_source or loc.declaration in model.containment_targets:
            continue
        entity, path = loc.binding_source
        principal, _ = loc.relation.storage_ends()
        role = (
            "principal"
            if loc.relation.navigation_sources[loc.source_name] is principal
            else "dependent"
        )
        for origin, declarations in views.items():
            applicable = [
                pairs
                for typ, pairs in declarations
                if typ in ancestry[entity] or entity in ancestry[typ]
            ]
            if applicable and all(path in pairs for pairs in applicable):
                for target in sorted({pairs[path] for pairs in applicable}):
                    yield label, role, origin, target


def locations(
    model: Model,
    tables: dict[str, Table],
    layouts: list[dict],
    relation_names: SqlNames,
    partners: dict[str, Relation],
    rules: list[ResolvedBinding],
) -> Iterator[ComplexNavigation]:
    """Instantiate inherited declarations for each flattened object or complex item row."""
    by_name = {table.name: table for table in tables.values()}
    scopes = {
        table.name: table.column_names[SET_COLUMN]
        for table in tables.values()
        if SET_COLUMN in table.key
    }
    sources = {table.name: (typ, "") for typ, table in tables.items() if typ in model.entities}
    for layout in layouts:
        parent = by_name[layout["owner_table"]]
        collection_path = member_source(sources.get(parent.name), layout["property"])
        # Recursive item tables represent more than one source path.
        if collection_path and "recursion" not in layout:
            sources[layout["collection_table"]] = collection_path
        if parent.name in scopes:
            key_names = [parent.column_names[key] for key in parent.key]
            scopes[layout["collection_table"]] = layout["owner_columns"][
                key_names.index(scopes[parent.name])
            ]
    cast_members = {
        (rule.source.storage_path, rule.source.navigation)
        for rule in rules
        if not rule.source.containment and rule.source.complex_types
    }
    paths = BindingPaths(model) if cast_members else None
    for owner_type, owner in tables.items():
        for path, node in owner.complex_nodes.items():
            member_names = set(node.members)
            inherited = tuple(model.lineage(node.type_name, "ComplexType"))
            derived = (
                model.with_subtypes((node.type_name,)).difference(inherited) if cast_members else ()
            )
            types = (*inherited, *sorted(derived))
            for base in types:
                for nav in edm_children(model.elements[base], "NavigationProperty"):
                    name = nav.attrib["Name"]
                    declaration = base + "." + name
                    member = path + "/" + name
                    binding_source = member_source(sources.get(owner.name), member)
                    guard = node.presence_column
                    subtype = None
                    inherited_fields = set()
                    if base not in inherited:
                        if (
                            not binding_source
                            or (binding_source[1], declaration) not in cast_members
                        ):
                            continue
                        subtype = base
                        # Keep distinct navigation declarations on sibling subtypes separate.
                        name = base + "/" + name
                        member = path + "/" + name
                        guard = subtype_presence(model, owner, path, base)
                    fields = navigation_fields(path + "/" + nav.attrib["Name"], nav)
                    if subtype and fields:
                        assert paths is not None
                        additional = paths.subtype_constraint_properties(
                            node.type_name, subtype, nav, declaration
                        )
                        qualified_fields = []
                        for child, referenced in fields:
                            relative = child.removeprefix(path + "/")
                            first = relative.split("/", 1)[0]
                            if first in additional:
                                declaring, _ = additional[first]
                                child = f"{path}/{declaring}/{relative}"
                            else:
                                inherited_fields.add(child)
                            qualified_fields.append((child, referenced))
                        fields = qualified_fields
                    if "Type" not in nav.attrib:
                        raise ValueError(
                            f"{base}.{name}: complex navigation requires an entity type"
                        )
                    target = model.navigation_target(nav)
                    if target not in model.entities:
                        raise ValueError(
                            f"{declaration}: unknown navigation target entity type {target}"
                        )
                    if name in member_names:
                        raise ValueError(f"Duplicate member: {owner.name}.{member}")
                    member_names.add(name)
                    source_name = f"{owner_type}.{member}"
                    if source_name in partners:
                        relation = partners[source_name]
                    else:
                        source_name = relation_names.claim(f"@complex/{owner.name}/{member}")
                        source = End(
                            owner_type, "0..1" if declaration in model.containment_targets else "*"
                        )
                        end = End(target, multiplicity(nav))
                        if fields and end.multiplicity == "*":
                            raise ValueError(
                                f"{declaration}: collection navigation cannot declare field constraints"
                            )
                        relation = Relation(source_name, end, source, fields)
                        relation.navigation_sources[source_name] = source
                        relation.read_delete_action(nav, source)
                    yield ComplexNavigation(
                        declaration,
                        owner,
                        member,
                        guard,
                        scopes.get(owner.name),
                        target,
                        binding_source,
                        relation,
                        source_name,
                        subtype,
                        frozenset(inherited_fields),
                    )
