"""EDM namespaces and document references shared by the XML readers."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from xml.etree.ElementTree import Element

from odatasql.http import join_service_url

MODERN = "http://docs.oasis-open.org/odata/ns/"
LEGACY = "http://schemas.microsoft.com/ado/"
EDM = {
    MODERN + "edm",
    LEGACY + "2006/04/edm",
    LEGACY + "2007/05/edm",
    LEGACY + "2008/09/edm",
    LEGACY + "2009/11/edm",
}

_SCHEMA_TAGS = {f"{{{uri}}}Schema" for uri in EDM}

XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def edm_children(parent: Element, path: str | None = None) -> list[Element]:
    """Select EDM children in the declaring element's XML namespace, in document order."""
    namespace = parent.tag.rpartition("}")[0].removeprefix("{")
    if path is None:
        return parent.findall(f"{{{namespace}}}*")
    return parent.findall(path, {"": namespace})


def edm_child(parent: Element, path: str) -> Element | None:
    """Find the first matching EDM child using the parent's XML namespace."""
    namespace = parent.tag.rpartition("}")[0].removeprefix("{")
    return parent.find(path, {"": namespace})


def edm_schemas(root: Element) -> Iterator[Element]:
    """Yield supported EDM schemas under the enclosing EDMX DataServices element."""
    for services in edm_children(root, "DataServices"):
        yield from (schema for schema in services if schema.tag in _SCHEMA_TAGS)


def iter_edm(root: Element) -> Iterator[Element]:
    """Visit a declaration in document order, skipping entire foreign extension subtrees."""
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(edm_children(node)))


def expand_alias(name: str, aliases: Mapping[str, str]) -> str:
    """Expand the namespace of one qualified name in the caller's scope."""
    prefix, separator, local = name.rpartition(".")
    return aliases.get(prefix, prefix) + separator + local


def expand_type_alias(name: str, aliases: Mapping[str, str]) -> str:
    """Resolve a scalar or collection type name in its declaring document's scope."""
    if name.startswith("Collection(") and name.endswith(")"):
        return f"Collection({expand_alias(name[11:-1], aliases)})"
    return expand_alias(name, aliases)


def schema_references(root: Element, document_uri: str) -> Iterator[tuple[Element, str]]:
    """Yield v4 reference declarations with the URI resolved at that XML element."""
    base = join_service_url(document_uri, root.get(XML_BASE, ""))
    for ref in root.findall(f"{{{MODERN}edmx}}Reference"):
        if "Uri" not in ref.attrib:
            raise ValueError(f"{document_uri}: EDMX Reference requires a Uri attribute")
        yield ref, join_service_url(
            join_service_url(base, ref.get(XML_BASE, "")), ref.attrib["Uri"]
        )
