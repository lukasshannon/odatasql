"""Compile Core.AlternateKeys into scoped SQLite uniqueness constraints."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from xml.etree.ElementTree import Element

from odatasql.csdl import PropertyRef, SimpleIdentifier
from odatasql.edm import KEY_PRIMITIVES
from odatasql.schema.expressions import (
    ApplicationExpression,
    expression,
    expression_children,
    literal_text,
)
from odatasql.schema.namespaces import expand_alias
from odatasql.sqlite.sources.references import EDM, Document
from odatasql.sqlite.storage.columns import literal, names, property_type, q
from odatasql.sqlite.storage.joined_keys import install_joined_key
from odatasql.sqlite.storage.resources import SET_COLUMN

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


@dataclass(frozen=True)
class Declaration:
    """An AlternateKeys annotation with its target, document, and resource scope."""

    target: str
    entity: str
    annotation: Element
    aliases: Mapping[str, str]
    document: Document | None
    qualifier: str | None = None
    origin: str | None = None
    navigation: bool = False
    source: str | None = None


def declarations(model: Model, containers: dict) -> Iterator[Declaration]:
    """Yield alternate-key annotations together with the scope in which each was declared."""
    targets: dict[str, tuple[Element, str, dict[str, Any]]] = {}
    seen = set()

    def declaration(
        target: str,
        entity: str,
        annotation: Element,
        aliases: Mapping[str, str],
        document: Document | None,
        qualifier: str | None,
        **scope: Any,
    ) -> Declaration:
        if (target, qualifier) in seen:
            raise ValueError(
                f"{target}: duplicate Core.AlternateKeys annotation with qualifier {qualifier!r}"
            )
        seen.add((target, qualifier))
        return Declaration(target, entity, annotation, aliases, document, qualifier, **scope)

    def on(
        node: Element, target: str, entity: str, aliases: Mapping[str, str], **scope: Any
    ) -> Iterator[Declaration]:
        for annotation in node.findall(EDM + "Annotation"):
            prefix, _, term = annotation.get("Term", "").rpartition(".")
            if term == "AlternateKeys" and aliases.get(prefix, prefix) == "Org.OData.Core.V1":
                namespace = target.partition("/")[0].rpartition(".")[0]
                origin = model.schema_sources.get(namespace)
                document = model.documents[origin] if origin is not None else None
                yield declaration(
                    target,
                    entity,
                    annotation,
                    aliases,
                    document,
                    annotation.get("Qualifier"),
                    **scope,
                )

    for name, entity_node in model.entities.items():
        targets[name] = (entity_node, name, {})
        for nav in entity_node.findall(EDM + "NavigationProperty"):
            targets[name + "/" + nav.attrib["Name"]] = (nav, name, {"navigation": True})
    for schema in model.schemas:
        for container in schema.findall(EDM + "EntityContainer"):
            owner = schema.attrib["Namespace"] + "." + container.attrib["Name"]
            for node in container.findall(EDM + "EntitySet"):
                resource = containers[owner]["resources"][node.attrib["Name"]]
                targets[resource["declaration"]] = (
                    node,
                    resource["entity_type"],
                    {"origin": resource["origin"]},
                )
    for target, (node, entity, scope) in targets.items():
        yield from on(node, target, entity, model.aliases, **scope)
    for annotations_group, external in (
        (model.annotations, False),
        (model.imported_annotations, True),
    ):
        for item in annotations_group:
            if item.term == "Org.OData.Core.V1.AlternateKeys" and item.target in targets:
                _, entity, scope = targets[item.target]
                yield declaration(
                    item.target,
                    entity,
                    item.element,
                    item.aliases,
                    model.documents[item.source],
                    item.qualifier,
                    source=item.source if external else None,
                    **scope,
                )


def constant(node: Element | None, kind: str) -> str | None:
    """Read a literal key member in attribute or element notation."""
    if node is None:
        return None
    actual, value = expression(node, {"Property"})
    if actual != kind:
        return None
    if isinstance(value, Element):
        if expression_children(value):
            raise ValueError(f"{kind} in an alternate key must contain only text")
        return literal_text(value) or None
    return value


def records(owner: Element, metadata: set[str]) -> list[Element] | None:
    """Read a literal collection of records from an annotation or Key property value."""
    kind, collection = expression(owner, metadata)
    if kind != "Collection" or not isinstance(collection, Element):
        return None
    items = expression_children(collection)
    return items if all(item.tag == EDM + "Record" for item in items) else None


def property_values(record: Element) -> dict[str, Element]:
    """Index assignments by property so a second assignment cannot silently change the key."""
    members = {}
    for member in record.findall(EDM + "PropertyValue"):
        name = member.attrib["Property"]
        if name in members:
            raise ValueError(f"Alternate key record assigns {name} more than once")
        members[name] = member
    return members


def check_record_type(
    model: Model, record: Element, declaration: Declaration, expected: str
) -> None:
    """Follow each complex base in its declaring document, starting in the annotation’s scope."""
    declared = record.get("Type")
    if declared is None:
        return
    qualified = expand_alias(declared, declaration.aliases)
    document = declaration.document
    name = qualified
    seen: set[tuple[str | None, str]] = set()
    identity: tuple[str | None, str]
    while name != expected:
        if document is None:
            node = model.elements.get(name)
            aliases = model.aliases
            identity = (None, name)
        else:
            resolved = document.resolve_record_type(name, model.documents)
            if resolved is None:
                break
            document, node = resolved
            aliases = document.aliases
            identity = (document.uri, name)
        if node is None or node.tag != EDM + "ComplexType" or identity in seen:
            break
        if not seen and node.get("Abstract") in ("true", "1"):
            raise ApplicationExpression(f"record type {qualified} is abstract")
        base = node.get("BaseType")
        if base is None:
            break
        seen.add(identity)
        name = expand_alias(base, aliases)
    if name != expected:
        raise ApplicationExpression(f"cannot establish {qualified} as {expected} or a derived type")


def key_members(model: Model, record: Element, declaration: Declaration) -> list[PropertyRef]:
    """Read the ordered property references from one alternate-key record."""
    check_record_type(model, record, declaration, "Org.OData.Core.V1.AlternateKey")
    key = property_values(record).get("Key")
    items = records(key, {"Property"}) if key is not None else None
    if not items:
        raise ApplicationExpression("expected literal key property references")
    members = []
    for item in items:
        check_record_type(model, item, declaration, "Org.OData.Core.V1.PropertyRef")
        fields = property_values(item)
        name = constant(fields.get("Name"), "PropertyPath")
        alias_node = fields.get("Alias")
        alias = constant(alias_node, "String")
        if not name or (alias_node is not None and alias is None):
            raise ApplicationExpression("expected literal key property references")
        members.append(PropertyRef(name, SimpleIdentifier(alias) if alias is not None else None))
    if len({ref.name for ref in members}) != len(members):
        raise ValueError("Alternate key repeats a property path")
    return members


def validate_aliases(
    model: Model, declaration: Declaration, refs: Iterable[PropertyRef], aliases: dict[str, str]
) -> None:
    """Check alternate-key aliases against member names and other aliases."""
    reserved = {
        node.attrib["Name"]
        for owner in model.lineage(declaration.entity)
        for node in model.entities[owner]
        if node.tag in (EDM + "Property", EDM + "NavigationProperty")
    }
    for ref in refs:
        if ref.alias is None:
            continue
        if ref.alias in reserved or aliases.setdefault(ref.alias, ref.name) != ref.name:
            raise ValueError(f"{declaration.target}: alternate key alias {ref.alias} is ambiguous")


def indexable_property(model: Model, table: Table, path: str) -> bool:
    """Determine whether a structural property has scalar storage suitable for an index."""
    if path not in table.structural_paths or path not in table.props:
        return False
    parts = path.split("/")
    if any("/".join(parts[:i]) not in table.complex_nodes for i in range(1, len(parts))):
        return False
    primitive, enum, _ = property_type(model, table.props[path])
    return enum is None and primitive in KEY_PRIMITIVES


def install_alternate_keys(
    model: Model,
    tables: dict[str, Table],
    declarations: Iterable[Declaration],
    identifiers: SqlNames,
) -> tuple[list[str], list[dict]]:
    """Install constraints for supported alternate keys and report how each key is handled."""
    report: list[dict] = []
    ddl = []
    for declaration in declarations:
        table = tables[declaration.entity]
        entry = {"target": declaration.target}
        if declaration.source is not None:
            entry["source_document"] = declaration.source
        if declaration.qualifier is not None:
            report.append(
                {
                    **entry,
                    "qualifier": declaration.qualifier,
                    "status": "application",
                    "reason": "qualified annotation requires a caller-selected context",
                }
            )
            continue
        if declaration.navigation:
            report.append(
                {**entry, "status": "application", "reason": "navigation collection scope"}
            )
            continue
        items = records(declaration.annotation, {"Term", "Qualifier"})
        if items is None:
            report.append(
                {**entry, "status": "application", "reason": "non-literal key collection"}
            )
            continue
        aliases: dict[str, str] = {}
        lineage = [tables[name] for name in reversed(list(model.lineage(declaration.entity)))]
        for item in items:
            try:
                key = key_members(model, item, declaration)
            except ApplicationExpression as exc:
                report.append({**entry, "status": "application", "reason": str(exc)})
                continue
            validate_aliases(model, declaration, key, aliases)
            mapping = {
                **entry,
                "properties": [ref.name for ref in key],
                "aliases": {ref.name: ref.alias for ref in key if ref.alias is not None},
            }
            report.append(mapping)
            paths = mapping["properties"]
            owners: dict[str, Table] = {}
            for path in paths:
                for candidate in lineage:
                    if indexable_property(model, candidate, path):
                        owners[path] = candidate
                        break
            if len(owners) != len(paths):
                mapping.update(
                    status="application",
                    reason="key requires an unsupported path or value comparison",
                )
                continue
            for path, owner in owners.items():
                owner.references.add(path)
            if declaration.origin is not None:
                mapping["origin"] = declaration.origin
            if any(owner is not table for owner in owners.values()):
                ddl.extend(
                    install_joined_key(lineage, owners, mapping, declaration.origin, identifiers)
                )
                continue
            columns = [table.column_names[path] for path in paths]
            predicate = ""
            if declaration.origin is not None:
                predicate = f" WHERE {q(SET_COLUMN)} = {literal(declaration.origin)}"
            elif SET_COLUMN in table.key:
                columns.insert(0, SET_COLUMN)
            name = identifiers.claim("@alternate/" + declaration.target)
            ddl.append(
                f"CREATE UNIQUE INDEX {q(name)} ON {q(table.name)} ({names(columns)}){predicate};"
            )
            mapping.update(status="sqlite", index=name, table=table.name, columns=columns)
    return ddl, report
