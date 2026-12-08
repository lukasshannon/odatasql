"""Read expressions attached to CSDL annotations and record property values."""

from collections.abc import Collection, Iterable
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import edm_children


class ApplicationExpression(Exception):
    """The compiler cannot enforce this expression in the current storage context."""


def expression_children(node: Element) -> list[Element]:
    """Return EDM expression children, ignoring annotations and foreign extension subtrees."""
    return [c for c in edm_children(node) if c.tag.rpartition("}")[2] != "Annotation"]


def literal_text(node: Element) -> str:
    """Read direct character data, including text after nested XML elements."""
    return (node.text or "") + "".join(child.tail or "" for child in node)


def expression(node: Element, metadata: Collection[str]) -> tuple[str | None, str | Element | None]:
    """Read one inline attribute or child expression, excluding nested annotations."""
    attributes = [
        (k, v) for k, v in node.attrib.items() if k not in metadata and not k.startswith("{")
    ]
    children = expression_children(node)
    if len(attributes) + len(children) > 1:
        owner = node.get("Property") or node.get("Term") or node.tag
        raise ValueError(f"{owner}: expected a single CSDL expression")
    if children:
        return children[0].tag.rpartition("}")[2], children[0]
    return attributes[0] if attributes else (None, None)


def has_constant_annotation(
    annotations: Iterable[Element], term: str, kind: str, expected: str
) -> bool:
    """Match an unqualified inline annotation in attribute or element notation."""
    for annotation in annotations:
        if annotation.get("Term") != term or "Qualifier" in annotation.attrib:
            continue
        actual_kind, value = expression(annotation, {"Term", "Qualifier"})
        if actual_kind != kind:
            continue
        if isinstance(value, Element) and not expression_children(value):
            value = literal_text(value)
        if isinstance(value, str):
            if kind == "Bool":
                value = value.strip(" \t\r\n")
            if value == expected:
                return True
    return False
