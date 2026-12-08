"""Resolve named members where one CSDL entity container extends another."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from xml.etree.ElementTree import Element

from odatasql.csdl import EntitySet, Singleton
from odatasql.schema.namespaces import LEGACY, expand_alias


def container_base(name: str, element: Element, aliases: Mapping[str, str]) -> str | None:
    """Resolve the container's base name in the declaration's own scope."""
    extends = element.get("Extends")
    if not extends:
        return None
    if element.tag.startswith("{" + LEGACY) and "." not in extends:
        return name.rpartition(".")[0] + "." + extends
    return expand_alias(extends, aliases)


def container_members(name: str, element: Element) -> dict[str, tuple[str, Element]]:
    """Index members sharing the container namespace, including non-table resources."""
    prefix = element.tag.removesuffix("EntityContainer")
    kinds = (
        {"EntitySet", "AssociationSet", "FunctionImport"}
        if prefix.startswith("{" + LEGACY)
        else {"EntitySet", "Singleton", "FunctionImport", "ActionImport"}
    )
    members = {}
    for child in element:
        if not child.tag.startswith(prefix):
            continue
        kind = child.tag[len(prefix) :]
        if kind not in kinds:
            continue
        label = child.attrib["Name"]
        if label in members:
            raise ValueError(f"Duplicate resource: {name}/{label}")
        members[label] = (kind, child)
    return members


def navigation_bindings(path: str, resource: EntitySet | Singleton) -> dict[str, str]:
    """Return the declared binding targets, indexed by their CSDL paths."""
    result = {}
    for binding in resource.navigation_property_bindings:
        if binding.path in result:
            raise ValueError(f"{path}: duplicate navigation binding {binding.path}")
        result[binding.path] = binding.target
    return result


def inherited_members(
    name: str,
    bases: Mapping[str, str | None],
    declarations: Mapping[str, dict[str, tuple[str, Element]]],
) -> Iterator[tuple[str, str, str, Element]]:
    """Visit each known declaration once, base-first, including in extension cycles."""
    chain: dict[str, None] = {}
    current: str | None = name
    while current is not None and current in declarations and current not in chain:
        chain[current] = None
        current = bases[current]
    seen: dict[str, str] = {}
    for owner in reversed(chain):
        for label, (kind, element) in declarations[owner].items():
            if label in seen and (kind != seen[label] or kind not in ("EntitySet", "Singleton")):
                raise ValueError(
                    f"{owner}/{label}: incompatible {kind} override of inherited {seen[label]}"
                )
            seen[label] = kind
            yield owner, label, kind, element
