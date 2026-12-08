"""Compile caller-selected open properties at the relational locations of their owning values."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.csdl import VALUE_FACETS, SimpleIdentifier
from odatasql.edm import PRIMITIVES, DateTimeOffset, Decimal, Duration, Spatial, TimeOfDay
from odatasql.sqlite.storage.structured import expand_properties

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.collection_order import CollectionTags
    from odatasql.sqlite.storage.identifiers import SqlNames
    from odatasql.sqlite.storage.structured import ComplexNode


def projected_property(model: Model, owner: str, name: str, edm_type: str) -> Element:
    """Construct a nullable property declaration for a caller-supplied open property."""
    collection = edm_type.startswith("Collection(") and edm_type.endswith(")")
    item = edm_type[11:-1] if collection else edm_type
    primitive = PRIMITIVES.get(item)
    target = model.elements.get(item)
    if primitive is None and (
        target is None or not target.tag.endswith(("}ComplexType", "}EnumType", "}TypeDefinition"))
    ):
        raise ValueError(f"{owner}/{name}: unsupported projection type {edm_type!r}")

    # The client supplied a type, without a service declaration limiting its value domain.
    # Named types retain the facet rules from their declarations.
    namespace = model.elements[owner].tag.rsplit("}", 1)[0] + "}"
    prop = Element(namespace + "Property", Name=name, Type=edm_type, Nullable="true")
    if primitive is Decimal:
        prop.set("Scale", "variable")
    elif primitive in (DateTimeOffset, Duration, TimeOfDay):
        prop.set("Precision", "12")
    elif primitive is not None and issubclass(primitive, Spatial):
        prop.set("SRID", "variable")
    model.validate_property_type(f"{owner}/{name}", prop)
    return prop


def resolve_projections(
    model: Model, tables: dict[str, Table], specifications: Iterable[tuple[str, str, str]]
) -> tuple[dict[str, dict[str, Element]], dict[str, dict[str, tuple[str, Element]]]]:
    """Validate projected names across inheritance and collect projections by declaring type."""
    by_owner: dict[str, dict[str, Element]] = defaultdict(dict)
    for owner, raw_name, edm_type in specifications:
        name: str = SimpleIdentifier(raw_name)
        if owner not in model.open_types:
            raise ValueError(
                f"{owner}: a projection requires the qualified name of an open entity type or open complex type"
            )
        if name in by_owner[owner]:
            raise ValueError(f"{owner}/{name}: duplicate projection")
        by_owner[owner][name] = projected_property(model, owner, name, edm_type)

    complex_members: dict[str, dict[str, tuple[str, Element]]] = {}
    for owner in sorted(model.with_subtypes(by_owner)):
        kind = "EntityType" if owner in tables else "ComplexType"
        members: dict[str, tuple[str, Element]] = {}
        declared = set(tables[owner].key_aliases.values()) if owner in tables else set()
        for ancestor in model.lineage(owner, kind):
            node = model.elements[ancestor]
            ns = node.tag.removesuffix(kind)
            declared.update(
                p.attrib["Name"]
                for p in node
                if p.tag in (ns + "Property", ns + "NavigationProperty")
            )
            for name, prop in by_owner.get(ancestor, {}).items():
                if name in members:
                    raise ValueError(f"{owner}: inherited projection already exists for {name}")
                members[name] = (ancestor, prop)
        if conflict := declared.intersection(members):
            raise ValueError(
                f"{owner}: projection collides with declared member or key alias {min(conflict)}"
            )
        if members and kind == "ComplexType":
            complex_members[owner] = members
    return by_owner, complex_members


def storage_location(table: Table, path: str) -> dict[str, str]:
    """Report the columns that distinguish an omitted open property from a supplied value."""
    entry = {
        "table": table.name,
        "property_path": path,
        "specified_column": table.column_names[path + "/@specified"],
    }
    if path in table.column_names:
        entry["column"] = table.column_names[path]
    return entry


def project_open_properties(
    model: Model,
    tables: dict[str, Table],
    specifications: Iterable[tuple[str, str, str]],
    table_names: SqlNames,
    collection_mappings: list[dict],
    collection_tables: list[Table],
    tags: dict[Element, CollectionTags],
    nested_order: dict[str, dict[str, CollectionTags]],
) -> dict:
    """Allocate columns for requested dynamic properties at each affected storage location."""
    by_owner, complex_members = resolve_projections(model, tables, specifications)
    result: dict[str, dict[str, dict]] = {}
    for owner, properties in sorted(by_owner.items()):
        ordered = dict(sorted(properties.items()))
        result[owner] = {}
        for name, prop in ordered.items():
            edm_type = prop.attrib["Type"]
            item_type = edm_type.removeprefix("Collection(").removesuffix(")")
            facets = {key: prop.attrib[key] for key in sorted(VALUE_FACETS & prop.attrib.keys())}
            result[owner][name] = {"type": edm_type}
            if definition := model.type_definitions.get(item_type):
                result[owner][name]["underlying_type"] = definition.underlying_type.edm_name
                facets = definition.facets.copy()
            elif enum := model.enums.get(item_type):
                result[owner][name]["underlying_type"] = enum.underlying_type.edm_name
            if facets:
                result[owner][name]["facets"] = facets
        if owner in tables:
            table = tables[owner]
            expand_properties(
                model,
                table,
                table_names,
                collection_mappings,
                collection_tables,
                tags,
                nested_order=nested_order,
                open_properties=ordered,
            )
            for name in ordered:
                result[owner][name].update(storage_location(table, "@dynamic/" + name))
        else:
            for entry in result[owner].values():
                entry["locations"] = []
    if not complex_members:
        return result

    # Include complex instances created by entity projections as well as declared properties.
    pending: deque[tuple[Table, str, ComplexNode, frozenset[tuple[str, str]]]] = deque(
        (table, path, node, frozenset())
        for table in (*tables.values(), *collection_tables)
        for path, node in table.complex_nodes.items()
        if node.type_name in complex_members
    )
    while pending:
        table, path, node, applied = pending.popleft()
        members = complex_members[node.type_name]
        properties = {}
        for name, (owner, prop) in sorted(members.items()):
            if (owner, name) in applied:
                raise ValueError(
                    f"{owner}/{name}: recursive open-property projection at {table.name}.{path}"
                )
            properties[name] = prop
        introduced = expand_properties(
            model,
            table,
            table_names,
            collection_mappings,
            collection_tables,
            tags,
            nested_order=nested_order,
            open_properties=properties,
            parent_path=path,
            parent_guard=node.presence_column,
        )
        for name, new_nodes in introduced.items():
            owner, _ = members[name]
            location = storage_location(table, path + "/@dynamic/" + name)
            result[owner][name]["locations"].append({"owner_path": path, **location})
            rules = applied | {(owner, name)}
            pending.extend(
                (child, member, value, rules)
                for child, member, value in new_nodes
                if value.type_name in complex_members
            )
    return result
