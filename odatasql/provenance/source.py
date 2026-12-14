"""Index original XML before alias expansion and legacy CSDL normalization."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from io import BytesIO, StringIO
from xml.etree import ElementTree as ET

from odatasql.schema.namespaces import EDM, LEGACY, MODERN, expand_alias

# Metadata can contain embedded credentials even for a completely offline compile.
# Refuse the recipe rather than silently altering a source fact.
CREDENTIAL = re.compile(
    r"(?i)(?:https?://[^/\s?#]+:[^/\s?#]*@|(?:^|[?&;\s])"
    r"(?:access_token|refresh_token|token|api[_-]?key|password|client_secret|sig)=\S+"
    r"|\bbearer\s+[a-z0-9._~+/=-]{12,})"
)
SECRET_NAMES = {
    "password",
    "authorization",
    "accesstoken",
    "refreshtoken",
    "apikey",
    "clientsecret",
}
PROTOCOL = {"DataServiceVersion", "MaxDataServiceVersion", "ODataVersion"}
# Unqualified attributes outside the CSDL vocabulary are extension facts too.
STANDARD = set("""
Name Namespace Alias Type Nullable MaxLength FixedLength Precision Scale Unicode Collation SRID
DefaultValue ConcurrencyMode BaseType Abstract OpenType HasStream UnderlyingType IsFlags Value
Partner ContainsTarget Property ReferencedProperty Action EntityType EntitySet EntitySetPath
IncludeInServiceDocument Extends Path Target Term Qualifier String Bool Int Float Decimal Binary
Date DateTimeOffset Duration Guid TimeOfDay EnumMember PropertyPath NavigationPropertyPath
AnnotationPath UrlRef Function IsBound IsComposable ActionImport FunctionImport ReturnType
AppliesTo BaseTerm Relationship FromRole ToRole Role Multiplicity Association Mode Aggregate
Version Uri TermNamespace TargetNamespace
""".split())


def split_name(name: str) -> tuple[str, str]:
    """Return the namespace and local name without guessing a prefix."""
    namespace, _, local = name.rpartition("}")
    return namespace.removeprefix("{"), local


def check_metadata(node: dict) -> None:
    """Fail closed on recognizable embedded secrets without echoing the text."""

    def sensitive(name: str) -> bool:
        return re.sub("[-_]", "", split_name(name)[1]).casefold() in SECRET_NAMES

    attrs = node["attributes"]
    values = [node.get("text", ""), node.get("tail", ""), *attrs.values()]
    term = attrs.get("Term", "").split(".")[-1]
    if (
        any(sensitive(key) and value for key, value in attrs.items())
        or any(CREDENTIAL.search(value) for value in values)
        or (sensitive(node["name"]) or sensitive(term))
        and (node.get("text", "").strip() or node["children"] or "String" in attrs)
    ):
        raise ValueError(
            "Source metadata may contain embedded credentials. Supply credential-free XML."
        )


def document_facts(content: bytes | str, aliases: Mapping[str, str]) -> dict:
    """Read scoped declarations and a lossless ordered index of decoded element content.

    Node numbers are local to this document. Keep the supplied document as the
    lexical authority for entity references, quoting, encoding and XML comments.
    """
    stream = BytesIO(content) if isinstance(content, bytes) else StringIO(content)
    raw = content if isinstance(content, bytes) else content.encode()
    nodes: list[dict] = []
    scopes: list[dict] = []
    stack: list[int] = []
    elements: list[ET.Element] = []
    for event, item in ET.iterparse(stream, events=("start-ns", "start", "end")):
        if event == "start-ns":
            prefix, uri = item
            scopes.append({"prefix": prefix, "uri": uri, "scope": len(nodes)})
        elif event == "end":
            stack.pop()
        else:
            index = len(nodes)
            if stack:
                nodes[stack[-1]]["children"].append(index)
            nodes.append({"name": item.tag, "attributes": item.attrib, "children": []})
            elements.append(item)
            stack.append(index)

    # Tail text is not necessarily available at the element's end event.
    for node, element in zip(nodes, elements, strict=True):
        if element.text is not None:
            node["text"] = element.text
        if element.tail is not None:
            node["tail"] = element.tail
        check_metadata(node)

    namespace, root = split_name(nodes[0]["name"])
    version = nodes[0]["attributes"].get("Version")
    doc: dict = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "edmx_namespace": namespace if root == "Edmx" else None,
        "edmx_version": version if root == "Edmx" else None,
        "protocol": {},
        "namespace_declarations": scopes,
        "schemas": [],
        "entity_containers": [],
        "nodes": nodes,
    }
    if namespace == MODERN + "edmx" and version:
        doc["protocol"]["ODataVersion"] = version
    services = {
        index
        for index in nodes[0]["children"]
        if split_name(nodes[index]["name"]) == (namespace, "DataServices")
    }
    schema_children = {child for index in services for child in nodes[index]["children"]}
    for index, node in enumerate(nodes):
        uri, kind = split_name(node["name"])
        attrs = node["attributes"]
        if (index == 0 and root == "Edmx") or index in services:
            for name, value in attrs.items():
                ns, local = split_name(name)
                if local in PROTOCOL and ns in (
                    "",
                    LEGACY + "2007/08/dataservices/metadata",
                    MODERN + "metadata",
                ):
                    doc["protocol"][local] = value
        if uri in EDM and kind == "Schema" and (index == 0 or index in schema_children):
            doc["schemas"].append(
                {
                    "node": index,
                    "namespace": attrs.get("Namespace"),
                    "alias": attrs.get("Alias"),
                    "edm_namespace": uri,
                    "version": attrs.get("Version"),
                }
            )
    index_annotations(doc, aliases)
    return doc


def index_annotations(doc: dict, aliases: Mapping[str, str]) -> None:
    """Attach extension attributes and ordered annotation node references to their owners."""
    nodes = doc["nodes"]
    counts: Counter[str] = Counter()
    for schema in doc["schemas"]:
        namespace = schema["namespace"]
        pending = [(schema["node"], namespace)]
        while pending:
            index, target = pending.pop()
            node = nodes[index]
            if (
                index == schema["node"]
                or "Name" in node["attributes"]
                or "Target" in node["attributes"]
            ):
                node["target"] = target
            attrs = node["attributes"]
            parent_namespace, parent_kind = split_name(node["name"])
            if parent_kind == "EntityContainer":
                doc["entity_containers"].append(
                    {
                        "node": index,
                        "namespace": namespace,
                        "name": attrs.get("Name"),
                        "attributes": attrs,
                    }
                )
            attributes = [name for name in attrs if name not in STANDARD]
            annotations = []
            children = []
            for child in node["children"]:
                entry = nodes[child]
                uri, local = split_name(entry["name"])
                if uri != parent_namespace or local in (
                    "Annotation",
                    "Documentation",
                    "ValueAnnotation",
                    "TypeAnnotation",
                ):
                    annotations.append(child)
                    counts[entry["name"]] += 1
                    continue
                fields = entry["attributes"]
                path = target
                if local == "Annotations" and "Target" in fields:
                    path = "".join(
                        expand_alias(part, aliases)
                        for part in re.split(r"([()/,@#])", fields["Target"])
                    )
                elif local == "PropertyRef":
                    path = f"{target}/$Key/{fields.get('Name', '')}"
                elif name := fields.get("Name"):
                    separator = "." if index == schema["node"] else "/"
                    path = f"{target}{separator}{name}"
                children.append((child, path))
            pending.extend(reversed(children))
            if attributes or annotations:
                node.setdefault("target", target)
                node["annotations"] = {"attributes": attributes, "elements": annotations}
                counts.update(attributes)
    doc["annotation_counts"] = dict(sorted(counts.items()))


def source_report(inputs: list[tuple[bytes | str, Mapping[str, str]]]) -> dict:
    """Collect the entry document first, followed by resolved reference documents."""
    documents = [document_facts(content, aliases) for content, aliases in inputs]
    targets: dict[str, list[dict]] = {}
    for number, document in enumerate(documents):
        for index, node in enumerate(document["nodes"]):
            if "target" in node:
                targets.setdefault(node["target"], []).append({"document": number, "node": index})
    return {"version": "1.0", "documents": documents, "targets": targets}
