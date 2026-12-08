"""Normalize schema-local references and structural collections in Microsoft CSDL documents."""

from __future__ import annotations

from xml.etree.ElementTree import Element

from odatasql.csdl import legacy_aliases
from odatasql.schema.containers import container_base
from odatasql.schema.namespaces import LEGACY, expand_alias, iter_edm

V3 = "{" + LEGACY + "2009/11/edm}"
ITEM_FACETS = {
    "Nullable",
    "MaxLength",
    "FixedLength",
    "Precision",
    "Scale",
    "Unicode",
    "Collation",
    "SRID",
}
BOOLEAN_FACETS = {"Nullable", "FixedLength", "Unicode"}


def boolean_attribute(name: str, value: str, target: str) -> str:
    """Read a legacy XML Schema boolean and return its canonical spelling."""
    value = value.strip(" \t\r\n")
    if value in ("true", "1"):
        return "true"
    if value in ("false", "0"):
        return "false"
    raise ValueError(f"{target}: invalid {name} {value!r}")


def normalize_collection(prop: Element, refs: list[Element], target: str) -> None:
    """Put both spellings into the collection form used by the relational compiler."""
    declared = prop.get("Type", "")
    if declared == "Collection":
        if len(refs) != 1:
            raise ValueError(f"{target}: Collection requires exactly one EDM TypeRef")
        (ref,) = refs
        item = ref.get("Type", "")
        if "." not in item or "(" in item or ")" in item:
            raise ValueError(f"{target}: TypeRef requires a qualified named item type")
        prop.set("Type", f"Collection({item})")
        for name, raw in ref.attrib.items():
            if name == "Type" or name.startswith("{"):
                continue
            if name not in ITEM_FACETS:
                raise ValueError(f"{target}: {name} is not an item facet on TypeRef")
            value = boolean_attribute(name, raw, target) if name in BOOLEAN_FACETS else raw
            if name in prop.attrib and prop.attrib[name] != value:
                raise ValueError(f"{target}: conflicting {name} facets on Property and TypeRef")
            prop.set(name, value)
        prop.remove(ref)
    elif refs:
        raise ValueError(f"{target}: TypeRef requires the property type Collection")


def normalize_schema(schema: Element) -> dict[str, str]:
    """Qualify references while their defining schema and its Using aliases are known."""
    aliases = legacy_aliases(schema)
    normalize_properties(schema)
    ns = schema.tag.removesuffix("Schema")
    attributes = {
        "Property": "Type",
        "EntityType": "BaseType",
        "ComplexType": "BaseType",
        "NavigationProperty": "Relationship",
        "EntitySet": "EntityType",
        "AssociationSet": "Association",
        "End": "Type",
    }
    for node in iter_edm(schema):
        kind = node.tag[len(ns) :]
        attribute = attributes.get(kind)
        if attribute in node.attrib:
            value = node.attrib[attribute]
            if value.startswith("Collection(") and value.endswith(")"):
                value = "Collection(" + expand_alias(value[11:-1], aliases) + ")"
            else:
                value = expand_alias(value, aliases)
            node.set(attribute, value)
        if kind == "Association":
            # An unnamed end takes the unqualified name of its entity type.
            for end in node.findall(ns + "End"):
                for required in ("Type", "Multiplicity"):
                    if not end.get(required, "").strip():
                        raise ValueError(
                            f"{schema.get('Namespace')}.{node.get('Name')}: "
                            f"association End requires a nonempty {required}"
                        )
                role = end.attrib.setdefault("Role", end.attrib["Type"].rpartition(".")[2])
                if not role.strip():
                    raise ValueError(
                        f"{schema.get('Namespace')}.{node.get('Name')}: empty association End Role"
                    )
        if kind == "EntityContainer" and "Extends" in node.attrib:
            name = schema.attrib["Namespace"] + "." + node.attrib["Name"]
            if base := container_base(name, node, aliases):
                node.set("Extends", base)
        if kind == "End" and "EntitySet" in node.attrib:
            container, separator, resource = node.attrib["EntitySet"].rpartition(".")
            node.set("EntitySet", expand_alias(container, aliases) + separator + resource)
    return aliases


def normalize_properties(schema: Element) -> None:
    """Normalize Boolean property facets and translate legacy collection declarations."""
    ns = schema.tag.removesuffix("Schema")
    for declaration in schema:
        if declaration.tag not in (ns + "EntityType", ns + "ComplexType"):
            continue
        for prop in declaration.findall(ns + "Property"):
            target = (
                f"{schema.attrib['Namespace']}.{declaration.attrib['Name']}/{prop.attrib['Name']}"
            )
            for name in BOOLEAN_FACETS.intersection(prop.attrib):
                prop.set(name, boolean_attribute(name, prop.attrib[name], target))
            refs = prop.findall(ns + "TypeRef")
            if ns == V3:
                # CSDL 3.0 spells the symbolic SRID "Variable". Normalize both
                # declaration sites before merging collection item facets.
                for node in (prop, *refs):
                    if node.get("SRID", "").strip(" \t\r\n") == "Variable":
                        node.set("SRID", "variable")
            declared = prop.get("Type", "")
            if not (refs or declared == "Collection" or declared.startswith("Collection(")):
                continue
            if ns != V3:
                if refs or declared == "Collection":
                    raise ValueError(f"{target}: structural collection TypeRef requires CSDL 3.0")
                continue
            normalize_collection(prop, refs, target)
