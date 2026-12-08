"""Resolve offline CSDL XML documents using document-local namespace scopes."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import chain
from typing import Self

from odatasql.csdl import SchemaNamespace, SimpleIdentifier
from odatasql.schema.metadata import EDM, EDMX, DocumentScope, parse_metadata
from odatasql.schema.namespaces import edm_children, expand_alias, expand_type_alias, iter_edm

# A missing declaration name requests every declaration in the selected schema.
type SchemaRequest = tuple[str, str, str | None]

TYPE_ATTRIBUTES = {
    "EntityType": ("BaseType",),
    "ComplexType": ("BaseType",),
    "Property": ("Type",),
    "NavigationProperty": ("Type",),
    "EntityContainer": ("Extends",),
    "EntitySet": ("EntityType",),
    "Singleton": ("Type",),
    "TypeDefinition": ("UnderlyingType",),
    "EnumType": ("UnderlyingType",),
}


@dataclass(frozen=True)
class AnnotationFilter:
    """Namespace and qualifier restrictions on imported annotation groups."""

    term_namespace: str
    qualifier: str | None
    target_namespace: str | None

    @classmethod
    def from_element(cls, node: ET.Element) -> Self:
        """Read an IncludeAnnotations selector in the importing document's scope."""
        return cls(
            SchemaNamespace(node.attrib["TermNamespace"]),
            SimpleIdentifier(node.attrib["Qualifier"]) if "Qualifier" in node.attrib else None,
            (
                SchemaNamespace(node.attrib["TargetNamespace"])
                if "TargetNamespace" in node.attrib
                else None
            ),
        )

    def matches(self, term: str, qualifier: str | None, target: str) -> bool:
        """Test a term, qualifier, and target namespace against this import filter."""
        return (
            self.term_namespace == term
            and self.qualifier in (None, qualifier)
            and self.target_namespace in (None, target)
        )


@dataclass(frozen=True)
class TargetedAnnotation:
    """An annotation with the source scope needed to interpret its target and expression."""

    target: str
    term: str
    qualifier: str | None
    element: ET.Element
    source: str
    version: str | None
    aliases: dict[str, str]


class Document(DocumentScope):
    """Index declarations and annotation imports using aliases local to one v4 EDMX document."""

    def __init__(self, uri: str, root: ET.Element) -> None:
        if root.tag != EDMX + "Edmx":
            raise ValueError(f"{uri}: external reference resolution requires OData v4 EDMX")
        super().__init__(uri, root)
        self.uri = uri
        self.version = root.get("Version")
        self._named_declarations: dict[str, dict[str, list[ET.Element]]] = {}
        self.annotation_filters: dict[str, list[AnnotationFilter]] = {}
        for target, ref in self.references.items():
            filters = [
                AnnotationFilter.from_element(node)
                for node in ref.findall(EDMX + "IncludeAnnotations")
            ]
            if filters:
                self.annotation_filters[target] = filters

    def expand_alias(self, name: str) -> str:
        """Expand a qualified name in this document's namespace scope."""
        return expand_alias(name, self.aliases)

    def annotations(
        self, filters: Collection[AnnotationFilter] | None = None
    ) -> Iterator[TargetedAnnotation]:
        """Read explicitly targeted annotations using the aliases of their source."""
        for schema in self.schemas.values():
            for group in schema.findall(EDM + "Annotations"):
                # The target namespace comes from the root declaration, even
                # for operation targets that include qualified parameter types.
                # Resolve every qualified name, including casts and parameter types.
                parts = re.split(r"([()/,@#])", group.attrib["Target"])
                target = "".join(self.expand_alias(part) for part in parts)
                namespace = self.expand_alias(parts[0]).rpartition(".")[0]
                for node in group.findall(EDM + "Annotation"):
                    term = self.expand_alias(node.attrib["Term"])
                    term_namespace = term.rpartition(".")[0]
                    qualifier = node.get("Qualifier", group.get("Qualifier"))
                    if filters is not None and not any(
                        f.matches(term_namespace, qualifier, namespace) for f in filters
                    ):
                        continue
                    if "Qualifier" in node.attrib and "Qualifier" in group.attrib:
                        raise ValueError(f"{target}: qualifier on both annotation and group")
                    yield TargetedAnnotation(
                        target, term, qualifier, node, self.uri, self.version, self.aliases
                    )

    def named_declarations(self, schema: ET.Element, name: str) -> list[ET.Element]:
        """Find declarations by name in one local schema, including operation overloads."""
        namespace = schema.attrib["Namespace"]
        if namespace not in self._named_declarations:
            by_name = defaultdict(list)
            for node in edm_children(schema):
                if "Name" in node.attrib:
                    by_name[node.attrib["Name"]].append(node)
            self._named_declarations[namespace] = by_name
        return self._named_declarations[namespace].get(name, [])

    def resolve_record_type(
        self,
        name: str,
        documents: dict[str, Document],
        references: Mapping[str, str | bytes] | None = None,
    ) -> tuple[Document, ET.Element] | None:
        """Look up a structured type through this document's local namespace bindings."""
        namespace, _, local = name.rpartition(".")
        source = self.sources.get(namespace)
        if source is None:
            return None
        document = documents.get(source)
        if document is None:
            if references is None or source not in references:
                return None
            document = documents[source] = Document(
                source, parse_metadata(references[source], source)
            )
        schema = document.schemas.get(namespace)
        if schema is None:
            return None
        matches = document.named_declarations(schema, local)
        if len(matches) != 1 or matches[0].tag not in (EDM + "ComplexType", EDM + "EntityType"):
            return None
        return document, matches[0]

    def qualify(self, name: str, pending: deque[SchemaRequest]) -> str:
        """Qualify a type reference and queue its external dependency for linking."""
        collection = name.startswith("Collection(") and name.endswith(")")
        value = name[11:-1] if collection else name
        prefix, _, local = value.rpartition(".")
        namespace = self.aliases.get(prefix, prefix)
        if namespace != "Edm":
            if namespace not in self.sources:
                raise ValueError(f"{self.uri}: {value} is outside this document's namespace scope")
            pending.append((self.sources[namespace], namespace, local))
        qualified = f"{namespace}.{local}"
        return f"Collection({qualified})" if collection else qualified

    def qualify_declaration(self, declaration: ET.Element, pending: deque[SchemaRequest]) -> None:
        """Resolve references in the declaration using its source document's aliases."""
        if declaration.tag == EDM + "Annotations":
            return  # Out-of-line groups are resolved in their original document scope.
        for node in iter_edm(declaration):
            tag = node.tag[len(EDM) :]
            for attribute in TYPE_ATTRIBUTES.get(tag, ()):
                if attribute in node.attrib:
                    node.set(attribute, self.qualify(node.attrib[attribute], pending))
            paths: tuple[str, ...] = ()
            if tag == "NavigationPropertyBinding":
                paths = ("Path", "Target")
            elif tag == "NavigationProperty" and "Partner" in node.attrib:
                paths = ("Partner",)
            for attribute in paths:
                parts = node.attrib[attribute].split("/")
                node.set(
                    attribute,
                    "/".join(
                        self.qualify(part, pending) if "." in part else part for part in parts
                    ),
                )
            if tag in ("Parameter", "ReturnType") and "Type" in node.attrib:
                # Operation signatures need canonical names even for types without SQL storage.
                node.set("Type", expand_type_alias(node.attrib["Type"], self.aliases))
            if tag == "Annotation":
                node.set("Term", self.expand_alias(node.attrib["Term"]))
            elif tag == "Record" and "Type" in node.attrib:
                node.set("Type", self.expand_alias(node.attrib["Type"]))


def unresolved_includes(documents: Mapping[str, Document]) -> list[dict[str, str]]:
    """List included namespaces whose source documents were not supplied."""
    return [
        {"document": owner, "uri": source, "namespace": ns}
        for owner in sorted(documents)
        for source, ns in sorted(documents[owner].includes)
        if source not in documents
    ]


def linked_schemas(
    entry: Document, uri: str, references: Mapping[str, str | bytes]
) -> tuple[dict[ET.Element, str | None], dict[str, Document], dict[str, str]]:
    """Qualify relational declarations before passing them to the single-model compiler."""
    if uri in references:
        raise ValueError(f"Entry document already supplied: {uri}")
    documents = {uri: entry}
    # Direct includes expose whole schemas, including derived types. Beyond that
    # boundary follow just the declarations needed by those types and containers.
    pending: deque[SchemaRequest] = deque((uri, ns, None) for ns in entry.schemas)
    pending.extend((source, ns, None) for source, ns in entry.includes if source in references)
    selected: dict[ET.Element, set[ET.Element]] = {}
    owners: dict[str, str] = {}
    visited: set[SchemaRequest] = set()

    while pending:
        source, namespace, name = pending.popleft()
        if (source, namespace, name) in visited:
            continue
        visited.add((source, namespace, name))
        if source not in documents:
            if source not in references:
                raise ValueError(
                    f"Supply --reference for {source} to resolve namespace {namespace}"
                )
            documents[source] = Document(source, parse_metadata(references[source], source))
        document = documents[source]
        schema = document.schemas.get(namespace)
        if schema is None:
            raise ValueError(f"{source} does not declare included namespace {namespace}")
        owner = owners.setdefault(namespace, source)
        if owner != source:
            first, second = sorted((owner, source))
            raise ValueError(f"Schema namespace {namespace} resolves to both {first} and {second}")
        declarations = selected.setdefault(schema, set())
        matches = (
            edm_children(schema) if name is None else document.named_declarations(schema, name)
        )
        if name is not None and not matches:
            raise ValueError(f"{source} does not declare {namespace}.{name}")
        for declaration in matches:
            if declaration not in declarations:
                declarations.add(declaration)
                document.qualify_declaration(declaration, pending)

    # Put the entry document first and retain declaration order within each
    # document. Discovery order depends on the order of the reference elements.
    schema_versions = {}
    for source in [uri, *sorted(documents.keys() - {uri})]:
        document = documents[source]
        for schema in document.schemas.values():
            if schema in selected:
                linked = ET.Element(schema.tag, schema.attrib.copy())
                linked.extend(node for node in schema if node in selected[schema])
                schema_versions[linked] = document.version
    return schema_versions, documents, owners


def included_annotations(
    entry: Document,
    documents: dict[str, Document],
    references: Mapping[str, str | bytes],
    owners: Mapping[str, str],
) -> tuple[list[TargetedAnnotation], list[dict]]:
    """Apply selection rules once per physical annotation, retaining document scopes."""
    annotations: list[TargetedAnnotation] = []
    missing = []
    requested: dict[str, set[AnnotationFilter]] = defaultdict(set)
    for owner, document in sorted(documents.items()):
        for source, filters in sorted(document.annotation_filters.items()):
            if owner != entry.uri:
                # Import annotations for schemas contributed by this dependency.
                # Its private imports cannot add constraints to the entry's own types.
                filters = [
                    replace(rule, target_namespace=ns)
                    for rule in filters
                    for ns, origin in sorted(owners.items())
                    if origin == owner and rule.target_namespace in (None, ns)
                ]
            if not filters:
                continue
            if source not in references and source not in documents:
                for rule in filters:
                    missing.append(
                        {
                            "document": owner,
                            "uri": source,
                            "term_namespace": rule.term_namespace,
                            "target_namespace": rule.target_namespace,
                            "qualifier": rule.qualifier,
                        }
                    )
            else:
                requested[source].update(filters)
    for source, selected_filters in sorted(requested.items()):
        annotation_document = documents.get(source)
        if annotation_document is None:
            annotation_document = documents[source] = Document(
                source, parse_metadata(references[source], source)
            )
        if annotation_document is not entry:
            annotations.extend(annotation_document.annotations(selected_filters))
    return annotations, missing


def link_record_types(
    schemas: Iterable[ET.Element],
    owners: Mapping[str, str],
    annotations: Iterable[TargetedAnnotation],
    documents: dict[str, Document],
    references: Mapping[str, str | bytes],
) -> None:
    """Load record types and their ancestors without importing their schemas as entity tables."""
    # Inline annotations travel with selected declarations. Out-of-line annotations
    # have already been selected by IncludeAnnotations in the originating document.
    roots = (
        (owners[schema.attrib["Namespace"]], declaration)
        for schema in schemas
        for declaration in edm_children(schema)
        if declaration.tag != EDM + "Annotations"
    )
    seen: set[tuple[str, str]] = set()
    for source, root in chain(roots, ((item.source, item.element) for item in annotations)):
        for record in iter_edm(root):
            if record.tag != EDM + "Record":
                continue
            declared = record.get("Type")
            if declared is None:
                continue
            document = documents[source]
            name = document.expand_alias(declared)
            while (document.uri, name) not in seen:
                seen.add((document.uri, name))
                resolved = document.resolve_record_type(name, documents, references)
                if resolved is None:
                    break
                document, node = resolved
                base = node.get("BaseType")
                if base is None:
                    break
                name = document.expand_alias(base)
