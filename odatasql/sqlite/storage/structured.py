"""Lay out structured properties as scalar columns and owned collection rows."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterator, Mapping
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING, NotRequired, TypedDict
from xml.etree.ElementTree import Element

from odatasql.edm import KEY_PRIMITIVES, Point
from odatasql.schema.namespaces import MODERN, edm_children
from odatasql.sqlite.storage.collection_order import CollectionTags, map_collection_order
from odatasql.sqlite.storage.columns import literal, property_type, q, reference_property
from odatasql.sqlite.storage.recursive_collections import add_node_identity, constrain_nodes

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


class SubtypeProperty(TypedDict):
    """A stored property that applies only to one branch of a complex hierarchy."""

    declaring_type: str
    name: str
    path: str
    presence_column: str


SubtypeMembers = Mapping[str, Mapping[tuple[str, str], Element]]


class StructuredValue(TypedDict):
    """Physical owner and optional presence marker for a complex or point property."""

    owner_table: str
    property: str
    type: str
    open_type: NotRequired[bool]
    srid: NotRequired[str]
    storage: NotRequired[dict]
    presence_column: NotRequired[str]
    parent_presence_column: NotRequired[str]
    type_column: NotRequired[str]
    type_values: NotRequired[list[str]]
    default_type: NotRequired[str | None]
    subtype_properties: NotRequired[list[SubtypeProperty]]


@dataclass(frozen=True)
class ComplexNode:
    """A flattened complex value and the presence column guarding its members."""

    type_name: str
    presence_column: str | None
    members: tuple[str, ...]


def runtime_type_column(
    model: Model, table: Table, path: str, claim: Callable[[str], str] | None = None
) -> str:
    """Add a discriminator for a complex occurrence that is used in a binding cast."""
    value = next(value for value in table.structured_values if value["property"] == path)
    if "type_column" in value:
        return value["type_column"]
    node = table.complex_nodes[path]
    key = path + "/@type"
    column = (claim or table.relationship_column_names.claim)(key)
    abstract = model.elements[node.type_name].get("Abstract") in ("true", "1")
    values = sorted(
        typ
        for typ in model.with_subtypes((node.type_name,))
        if model.elements[typ].tag.endswith("}ComplexType")
        and model.elements[typ].get("Abstract") not in ("true", "1")
    )
    table.props[key] = Element("Property", Name=key, Type="Edm.String")
    table.column_names[key] = column
    field = q(column)
    allowed = f"{field} IN ({', '.join(map(literal, values))})"
    present = q(node.presence_column) if node.presence_column else "1"
    if abstract:
        check = (
            f"CASE WHEN {present} THEN {field} IS NOT NULL AND {allowed} ELSE {field} IS NULL END"
        )
    else:
        check = f"{field} IS NULL OR ({present} AND {allowed})"
    table.constraints.append(f"CHECK ({check})")
    value["type_column"] = column
    value["type_values"] = values
    value["default_type"] = None if abstract else node.type_name
    return column


def subtype_presence(
    model: Model, table: Table, path: str, typ: str, claim: Callable[[str], str] | None = None
) -> str:
    """Compute presence for a member that only exists on a derived complex value."""
    marker = runtime_type_column(model, table, path, claim)
    name = f"{path}/{typ}/@present"
    if name not in table.comparison_names:
        physical = (claim or table.relationship_column_names.claim)(name)
        table.comparison_names[name] = physical
        types = sorted(model.with_subtypes((typ,)))
        expression = f"COALESCE({q(marker)} IN ({', '.join(map(literal, types))}), 0)"
        table.comparison_columns[physical] = f"{q(physical)} INTEGER AS ({expression}) VIRTUAL"
    return table.comparison_names[name]


def members_of(model: Model, qualified: str) -> Iterator[Element]:
    """Yield structural members in declaration order; navigation gets relationship storage."""
    for base in model.lineage(qualified, "ComplexType"):
        yield from edm_children(model.elements[base], "Property")


def resolve_key_property(
    model: Model, entity: str, properties: Mapping[str, Element], path: str
) -> Element:
    """Follow structural key paths through required, single-valued complex members."""
    root, *segments = path.split("/")
    prop = properties.get(root)
    if prop is None:
        raise ValueError(f"{entity}: unresolved primary key path {path}")
    for segment in segments:
        if prop.get("Nullable") != "false":
            raise ValueError(f"{entity}: nullable member in key path {path}")
        qualified = model.resolve(prop.attrib["Type"])
        declaration = model.elements.get(qualified)
        if declaration is None or not declaration.tag.endswith("}ComplexType"):
            raise ValueError(
                f"{entity}: key path {path} must traverse single-valued complex properties"
            )
        prop = next((p for p in members_of(model, qualified) if p.attrib["Name"] == segment), None)
        if prop is None:
            raise ValueError(f"{entity}: unresolved primary key path {path}")
    modern = prop.tag == "{" + MODERN + "edm}Property"
    if (segments or modern) and prop.get("Nullable") != "false":
        raise ValueError(f"{entity}: nullable member in key path {path}")
    if modern:
        # property_type resolves named types and maps enumerations to their integer type.
        primitive, _, _ = property_type(model, prop)
        if primitive not in KEY_PRIMITIVES:
            declared = prop.attrib["Type"]
            detail = (
                f" (underlying {primitive.edm_name})"
                if primitive and declared != primitive.edm_name
                else ""
            )
            raise ValueError(f"{entity}: {declared}{detail} is not an allowed key type for {path}")
    return prop


def complex_components(
    model: Model, table: Table, path: str
) -> dict[str, tuple[str | None, str | None]]:
    """Index structural nodes and leaves by their relative OData member paths."""
    components: dict[str, tuple[str | None, str | None]] = {}

    def visit(member: str, relative: str) -> None:
        if member in table.complex_nodes:
            node = table.complex_nodes[member]
            typ = node.type_name
            # Dynamic and derived members need a runtime layout of their own.
            if typ in model.open_types or typ in model.complex_base_types:
                raise ValueError(
                    f"{table.name}.{member}: open or polymorphic complex equality is unsupported"
                )
            components[relative] = (None, node.presence_column)
            for name in node.members:
                visit(member + "/" + name, relative + "/" + name)
        elif member in table.props:
            primitive, enum, _ = property_type(model, table.props[member])
            if primitive is None:
                raise ValueError(
                    f"{table.name}.{member}: unsupported member type {table.props[member].get('Type')}"
                )
            domain = (
                model.resolve(table.props[member].attrib["Type"])
                if enum is not None
                else primitive.edm_name
            )
            components[relative] = (domain, member)
        else:
            raise ValueError(
                f"{table.name}.{member}: complex equality requires inline scalar or complex members"
            )

    visit(path, "")
    return components


def constraint_paths(table: Table, field: str) -> Iterator[str]:
    """Include the stored members affected by an assignment to a whole object."""
    yield field
    node = table.complex_nodes.get(field)
    if node is not None:
        marker = field + "/@present"
        if marker in table.props:
            yield marker
        for name in node.members:
            yield from constraint_paths(table, field + "/" + name)


def record_point_default(
    table: Table,
    mapping: StructuredValue,
    primitive: type[Point],
    prop: Element,
    parent_guard: str | None,
    version: str | None,
) -> None:
    """Translate a point default into coordinate assignments and record its enclosing guard."""
    path = mapping["property"]
    try:
        point = primitive.from_csdl_default(prop.attrib["DefaultValue"], mapping["srid"], version)
    except ValueError as exc:
        raise ValueError(
            f"{table.name}.{path}: invalid {primitive.edm_name} DefaultValue: {exc}"
        ) from exc
    columns = {table.column_names[path + "/" + axis]: value for axis, value in point.items()}
    if "presence_column" in mapping:
        columns[mapping["presence_column"]] = 1
    table.point_defaults[path] = {"parent_presence_column": parent_guard, "columns": columns}


def owned_table(
    table: Table, owner_names: Mapping[str, str], child_name: str, guard: str | None = None
) -> tuple[Table, dict[str, str]]:
    """Reference the entire owner key and, for optional objects, its presence marker."""
    child = type(table)(child_name, {}, {})
    owner_reference = {}
    for key, key_prop in table.key.items():
        owner = "owner__" + owner_names[key]
        child.props[owner] = child.key[owner] = reference_property(key_prop)
        owner_reference[owner] = owner_names[key]
    if guard:
        # Rows may reference only an owner in which this complex value exists.
        unique = ", ".join(map(q, [*owner_reference.values(), guard]))
        constraint = f"UNIQUE ({unique})"
        if constraint not in table.constraints:
            table.constraints.append(constraint)
        owner_reference["owner_present"] = guard
        child.props["owner_present"] = Element(
            "Property",
            Name="owner_present",
            Type="Edm.Boolean",
            Nullable="false",
            DefaultValue="true",
        )
        child.constraints.append('CHECK ("owner_present" = 1)')
    child.constraints.append(
        f"FOREIGN KEY ({', '.join(map(q, owner_reference))}) REFERENCES {q(table.name)} "
        f"({', '.join(map(q, owner_reference.values()))}) ON DELETE CASCADE"
    )
    return child, owner_reference


def nullable_items(prop: Element) -> bool | None:
    """For a v4 collection an omitted Nullable facet leaves item nullability unknown."""
    value = prop.get("Nullable")
    if value is None and prop.tag == "{" + MODERN + "edm}Property":
        return None
    return value != "false"


def self_collections(model: Model, item_type: str) -> dict[str, Element]:
    """Find collection properties whose item type is the enclosing complex type."""
    declaration = model.elements.get(item_type)
    if declaration is None or not declaration.tag.endswith("}ComplexType"):
        return {}
    members = {}
    for prop in members_of(model, item_type):
        edm = prop.attrib["Type"]
        if (
            edm.startswith("Collection(")
            and edm.endswith(")")
            and model.resolve(edm[11:-1]) == item_type
        ):
            if "DefaultValue" in prop.attrib:
                raise ValueError(
                    f"{item_type}.{prop.attrib['Name']}: DefaultValue is invalid for a collection"
                )
            members[prop.attrib["Name"]] = prop
    return members


def expand_properties(
    model: Model,
    table: Table,
    table_names: SqlNames,
    mappings: list[dict],
    children: list[Table],
    tags: Mapping[Element, CollectionTags],
    active_types: tuple[str, ...] = (),
    recursive_paths: Collection[str] = (),
    *,
    nested_order: dict[str, dict[str, CollectionTags]],
    path_tags: Mapping[str, CollectionTags] | None = None,
    subtype_members: SubtypeMembers | None = None,
    open_properties: dict[str, Element] | None = None,
    parent_path: str = "",
    parent_guard: str | None = None,
    new_complex_nodes: list[tuple[Table, str, ComplexNode]] | None = None,
) -> dict[str, list[tuple[Table, str, ComplexNode]]]:
    """Expand declared fields, or append projections and return complex instances introduced by each one."""
    introduced: dict[str, list[tuple[Table, str, ComplexNode]]] = {}
    occurrence_order = dict(path_tags or {})
    derived = subtype_members or {}
    original_names = table.column_names.copy()
    if open_properties is None:
        original = table.props
        table.props = {}
        table.column_names = {}
    # Reserve scalar names first, including their case-collision suffixes.
    occupied = {name.casefold() for name in original_names.values()}

    def allocate(preferred: str) -> str:
        name = preferred
        suffix = 2
        while name.casefold() in occupied:
            name = f"{preferred}__{suffix}"
            suffix += 1
        occupied.add(name.casefold())
        return name

    def add(path: str, prop: Element, physical: str) -> None:
        table.props[path] = prop
        table.column_names[path] = physical

    def walk(
        path: str, prop: Element, guard: str | None = None, ancestors: tuple[str, ...] = ()
    ) -> None:
        if path in table.structural_paths:
            raise ValueError(f"Duplicate member: {table.name}.{path}")
        table.structural_paths.add(path)
        if path in recursive_paths:
            return
        edm = prop.attrib["Type"]
        qualified = model.resolve(edm)
        declaration = model.elements.get(qualified)
        preferred = "__".join(part for part in path.split("/") if part != "@dynamic")
        complex_type = declaration is not None and declaration.tag.endswith("}ComplexType")
        structured = complex_type or edm.startswith("Collection(")
        if structured and "DefaultValue" in prop.attrib:
            raise ValueError(
                f"{table.name}.{path}: DefaultValue requires a scalar primitive or enumeration"
            )
        if path in table.key and structured:
            raise ValueError(f"{table.name}.{path}: structured keys require scalar key paths")
        if edm.startswith("Collection("):
            if not edm.endswith(")"):
                raise ValueError(f"{path}: invalid collection type {edm}")
            child_name = table_names.table(f"{table.name}__{preferred}")
            child, owner_reference = owned_table(table, original_names, child_name, guard)
            owner_columns = list(child.key)
            child.props["ordinal"] = Element("Property", Name="ordinal", Type="Edm.Int64")
            item_type = model.resolve(edm[11:-1])
            recursive_props = self_collections(model, item_type)
            recursive_members = {name: nullable_items(p) for name, p in recursive_props.items()}
            if recursive_members:
                add_node_identity(child)
            else:
                child.key["ordinal"] = child.props["ordinal"]
            child.required.add("ordinal")
            child.constraints.append('CHECK ("ordinal" >= 0)')
            item = copy(prop)
            item.attrib = {**prop.attrib, "Name": "value", "Type": edm[11:-1]}
            root_nullable = nullable_items(prop)
            if any(nullable is not False for nullable in recursive_members.values()):
                item.set("Nullable", "true")
            child.props["value"] = item
            child.required.update(child.key)
            child.column_names = {k: k for k in child.props}
            mapping: dict = {
                "owner_table": table.name,
                "property": path,
                "collection_table": child_name,
                "owner_columns": owner_columns,
                "owner_reference": list(owner_reference.items()),
                "position": "ordinal",
                "item_type": item_type,
                "nullable_items": root_nullable,
            }
            if guard:
                mapping["parent_presence_column"] = guard
                mapping["owner_presence_column"] = "owner_present"
            if "Collation" in prop.attrib:
                mapping["source_collation"] = prop.attrib["Collation"]
            mappings.append(mapping)
            children.append(child)
            item_ancestors = ancestors
            if recursive_members and ancestors and ancestors[-1] == item_type:
                item_ancestors = ancestors[:-1]
            expand_properties(
                model,
                child,
                table_names,
                mappings,
                children,
                tags,
                item_ancestors,
                {"value/" + name for name in recursive_members},
                nested_order=nested_order,
                path_tags={
                    "value/" + target.removeprefix(path + "/"): rules
                    for target, rules in occurrence_order.items()
                    if target.startswith(path + "/")
                },
                subtype_members=(
                    {
                        "value" + target.removeprefix(path): members
                        for target, members in derived.items()
                        if target == path or target.startswith(path + "/")
                    }
                    if not recursive_members
                    else None
                ),
                new_complex_nodes=new_complex_nodes,
            )
            if recursive_members:
                mapping["recursion"] = constrain_nodes(
                    child, owner_columns, recursive_members, root_nullable
                )
                for name, member in recursive_props.items():
                    override = occurrence_order.get(path + "/" + name)
                    map_collection_order(
                        child,
                        mapping["recursion"]["members"][name],
                        owner_columns,
                        tags.get(member),
                        table_names,
                        member=name,
                        root_children=False if override else None,
                    )
                    if override:
                        member_mapping = mapping["recursion"]["members"][name]
                        root_mapping = member_mapping.setdefault("root_occurrence", {})
                        map_collection_order(
                            child,
                            root_mapping,
                            owner_columns,
                            {**tags.get(member, {}), **override},
                            table_names,
                            member=name,
                            root_children=True,
                        )
            map_collection_order(
                child,
                mapping,
                owner_columns,
                {**tags.get(prop, {}), **occurrence_order.get(path, {})},
                table_names,
                member="" if recursive_props else None,
            )
            return
        primitive, _, facets = property_type(model, prop)
        point_type = primitive if primitive is not None and issubclass(primitive, Point) else None
        if point_type is not None or complex_type:
            if qualified in ancestors:
                raise ValueError(f"{table.name}.{path}: recursive complex type {qualified}")
            if path in table.key:
                raise ValueError(f"{table.name}.{path}: unsupported structured key")
            members = (
                point_type.members(facets)
                if point_type is not None
                else members_of(model, qualified)
            )
            value_mapping: StructuredValue = {
                "owner_table": table.name,
                "property": path,
                "type": edm,
            }
            if complex_type and qualified in model.open_types:
                value_mapping["open_type"] = True
            table.structured_values.append(value_mapping)
            if point_type is not None:
                value_mapping["srid"] = point_type.srid_facet(facets)
                value_mapping["storage"] = {
                    "dialect": "sqlite",
                    "format": "coordinate-columns",
                    "primitive": point_type.edm_name,
                    "srid": value_mapping["srid"],
                    "encode": f"odatasql.edm.{point_type.__name__}.to_sql",
                    "decode": f"odatasql.edm.{point_type.__name__}.from_sql",
                }
            parent_guard = guard
            if parent_guard:
                value_mapping["parent_presence_column"] = parent_guard
            if prop.get("Nullable") != "false":
                marker = allocate(preferred + "__present")
                add(
                    path + "/@present",
                    Element("Property", Name=marker, Type="Edm.Boolean", DefaultValue="false"),
                    marker,
                )
                table.required.add(path + "/@present")
                if guard:
                    table.constraints.append(f"CHECK ({q(marker)} = 0 OR {q(guard)} = 1)")
                guard = marker
                value_mapping["presence_column"] = marker
            if complex_type and nested_order:
                # The enclosing occurrence wins over rules on the complex type. Visit
                # derived types first so each level only supplies the missing terms.
                for base in reversed(list(model.lineage(qualified, "ComplexType"))):
                    for relative, rules in nested_order.get(base, {}).items():
                        target = path + "/" + relative
                        occurrence_order[target] = {**rules, **occurrence_order.get(target, {})}
            member_names = []
            for member in members:
                name = member.attrib["Name"]
                walk(path + "/" + name, member, guard, (*ancestors, qualified))
                member_names.append(name)
            if complex_type:
                node = table.complex_nodes[path] = ComplexNode(
                    qualified, guard, tuple(member_names)
                )
                for (owner, name), member in sorted(derived.get(path, {}).items()):
                    member_path = f"{path}/{owner}/{name}"
                    member_guard = subtype_presence(model, table, path, owner, allocate)
                    value_mapping.setdefault("subtype_properties", []).append(
                        {
                            "declaring_type": owner,
                            "name": name,
                            "path": member_path,
                            "presence_column": member_guard,
                        }
                    )
                    # This branch is selected by a finite binding path. Track ordinary
                    # recursion afresh inside its declared value.
                    walk(member_path, member, member_guard)
                if new_complex_nodes is not None:
                    new_complex_nodes.append((table, path, node))
            if point_type is not None and value_mapping["srid"] == "variable":
                srid_column = table.column_names[path + "/SRID"]
                table.constraints.append(f"CHECK ({q(srid_column)} >= 0)")
            if point_type is not None and "DefaultValue" in prop.attrib:
                record_point_default(
                    table,
                    value_mapping,
                    point_type,
                    prop,
                    parent_guard,
                    model.default_versions[prop],
                )
            return
        physical = original_names[path] if path in original_names else allocate(preferred)
        domains = [
            model.allowed_values[node]
            for node in (declaration, prop)
            if node in model.allowed_values
        ]
        if domains:
            table.allowed_values[path] = domains
        if guard:
            if prop.get("Nullable") == "false":
                table.constraints.append(f"CHECK ({q(guard)} = 0 OR {q(physical)} IS NOT NULL)")
                table.required_when_present[physical] = guard
            table.constraints.append(f"CHECK ({q(guard)} = 1 OR {q(physical)} IS NULL)")
            table.presence_guards[path] = guard
            source = prop
            prop = copy(source)
            prop.attrib = {k: v for k, v in source.attrib.items() if k != "Nullable"}
            if source in model.default_versions:
                model.default_versions[prop] = model.default_versions[source]
        elif prop.get("Nullable") == "false":
            table.required.add(path)
        add(path, prop, physical)

    if open_properties is None:
        for name, prop in original.items():
            walk(name, prop, ancestors=active_types)
    else:
        prefix = parent_path + "/" if parent_path else ""
        for name, prop in open_properties.items():
            new_complex_nodes = introduced[name] = []
            path = prefix + "@dynamic/" + name
            marker = allocate("@specified/" + prefix + name)
            marker_path = path + "/@specified"
            add(
                marker_path,
                Element("Property", Name=marker, Type="Edm.Boolean", DefaultValue="false"),
                marker,
            )
            table.required.add(marker_path)
            if parent_guard is not None:
                table.constraints.append(f"CHECK ({q(marker)} = 0 OR {q(parent_guard)} = 1)")
            walk(path, prop, guard=marker)
    return introduced
