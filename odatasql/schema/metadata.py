"""Namespace declarations and references visible in one CSDL XML document."""

from __future__ import annotations

from xml.etree.ElementTree import Element, ParseError, fromstring

from odatasql.csdl import RESERVED_NAMESPACES, SchemaNamespace, SimpleIdentifier
from odatasql.schema.namespaces import MODERN, schema_references

EDM = "{" + MODERN + "edm}"
EDMX = "{" + MODERN + "edmx}"


def parse_metadata(content: str | bytes, source: str) -> Element:
    """Parse XML and identify the document responsible for syntax or encoding errors."""
    try:
        return fromstring(content)
    except ParseError as exc:
        # SyntaxError formats its filename differently across platforms. Keep the
        # complete URI in the message and retain ElementTree's code and position.
        exc.msg = f"{source}: {exc.msg}"
        raise
    except (LookupError, ValueError) as exc:
        raise ValueError(f"{source}: {exc}") from exc


class DocumentScope:
    """Index local declarations and resolve included schema aliases relative to one metadata URI."""

    def __init__(self, uri: str, root: Element) -> None:
        self.schemas: dict[str, Element] = {}
        self.sources: dict[str, str] = {}
        self.references: dict[str, Element] = {}
        self.includes: list[tuple[str, str]] = []
        self.aliases: dict[str, str] = {}
        declarations = []
        wrapper = root.tag.removesuffix("Edmx")
        for schema in root.findall(f"{wrapper}DataServices/{EDM}Schema"):
            namespace = SchemaNamespace(schema.attrib["Namespace"])
            if namespace in self.schemas:
                raise ValueError(f"{uri}: duplicate schema namespace {namespace}")
            self.schemas[namespace] = schema
            self.sources[namespace] = uri
            declarations.append(schema)

        for ref, target in schema_references(root, uri):
            if target in self.references:
                raise ValueError(f"{uri}: duplicate reference to {target}")
            self.references[target] = ref
            includes = ref.findall(EDMX + "Include")
            if not includes and ref.find(EDMX + "IncludeAnnotations") is None:
                raise ValueError(
                    f"{uri}: reference to {target} requires an EDMX Include or IncludeAnnotations"
                )
            for include in includes:
                namespace = SchemaNamespace(include.attrib["Namespace"])
                if namespace in self.sources:
                    raise ValueError(f"{uri}: duplicate namespace {namespace}")
                self.sources[namespace] = target
                self.includes.append((target, namespace))
                declarations.append(include)

        # An alias can collide with a namespace declared later in the document.
        for declaration in declarations:
            if "Alias" in declaration.attrib:
                alias = SimpleIdentifier(declaration.attrib["Alias"])
                if alias in self.sources or alias in self.aliases or alias in RESERVED_NAMESPACES:
                    raise ValueError(f"{uri}: conflicting or reserved alias {alias}")
                self.aliases[alias] = declaration.attrib["Namespace"]
