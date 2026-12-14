"""Render the same source inventory in the offline HTML and Markdown recipes."""

from __future__ import annotations

import json
from collections.abc import Iterator
from html import escape

from .source import split_name


def attributes(values: dict) -> str:
    """Quote XML-decoded values, keeping embedded line breaks inside a single label."""
    return " ".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in values.items()
    )


def annotation_lines(doc: dict, node: dict) -> Iterator[str]:
    """Show the owning declaration and the full ordered expression under each annotation."""
    annotations = node["annotations"]
    for key in annotations["attributes"]:
        yield attributes({key: node["attributes"][key]})
    pending = [(index, 0) for index in reversed(annotations["elements"])]
    while pending:
        index, depth = pending.pop()
        child = doc["nodes"][index]
        text = child.get("text", "")
        label = child["name"]
        if child["attributes"]:
            label += " " + attributes(child["attributes"])
        if text.strip():
            label += " " + json.dumps(text, ensure_ascii=False)
        yield "  " * min(depth, 20) + label
        pending.extend((item, depth + 1) for item in reversed(child["children"]))


def inventory(source: dict) -> Iterator[tuple[str, list[str]]]:
    """Group facts by document and declaration, including unmapped CSDL objects."""
    for number, doc in enumerate(source["documents"]):
        lines: list[str] = []
        if doc["edmx_namespace"]:
            lines.append(f"EDMX {doc['edmx_version'] or 'unspecified'} · {doc['edmx_namespace']}")
        if doc["protocol"]:
            lines.append(attributes(doc["protocol"]))
        for schema in doc["schemas"]:
            lines.append(
                f"Schema {schema['namespace']} · EDM {schema['edm_namespace']} · "
                f"alias {schema['alias'] or 'none'}"
            )
        for container in doc["entity_containers"]:
            lines.append(
                f"Container {container['namespace']}.{container['name']} · "
                + attributes(container["attributes"])
            )
        if not lines:
            lines.append("No declared version or schema.")
        yield f"Document {number}" + (" · entry" if not number else " · reference"), lines
        if doc["namespace_declarations"]:
            yield "Namespace declarations", [
                f"Node {item['scope']} · {item['prefix'] or '(default)'} = {item['uri']}"
                for item in doc["namespace_declarations"]
            ]
        if doc["annotation_counts"]:
            yield "Pass-through annotations by expanded name", [
                f"{count} × {name}" for name, count in doc["annotation_counts"].items()
            ]
        for index, node in enumerate(doc["nodes"]):
            if "annotations" in node:
                kind = split_name(node["name"])[1]
                title = f"{node['target']} · {kind} · node {index}"
                if qualifier := node["attributes"].get("Qualifier"):
                    title += f" · {qualifier}"
                yield title, list(annotation_lines(doc, node))


def source_markdown(report: dict) -> list[str]:
    """Keep arbitrary source text inside indented Markdown code blocks."""
    if not (source := report.get("source")):
        return []
    lines = [
        "## Source",
        "",
        "See `source.documents` and `source.targets` in [mapping.json](mapping.json).",
        "",
    ]
    for title, values in inventory(source):
        for value in (title, *values):
            lines.extend("    " + line for line in value.splitlines())
        lines.append("")
    return lines


def source_html(report: dict) -> str:
    """Keep the source details collapsible and treat all metadata as plain text."""
    if not (source := report.get("source")):
        return ""
    groups = [
        '<details id="source"><summary>Source</summary>',
        '<p>See <code>source.documents</code> and <code>source.targets</code> in <a href="mapping.json">mapping.json</a>.</p>',
    ]
    for title, values in inventory(source):
        groups.append(f"<h3>{escape(title)}</h3>")
        groups.append(
            '<pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
            + escape("\n".join(values))
            + "</pre>"
        )
    return "".join(groups) + "</details>"


def annotation_details(report: dict, target: str) -> str:
    """Show inline and externally targeted annotations beside a mapped declaration."""
    source = report.get("source", {})
    lines: list[str] = []
    for location in source.get("targets", {}).get(target, []):
        doc = source["documents"][location["document"]]
        node = doc["nodes"][location["node"]]
        if "annotations" in node:
            lines.extend(annotation_lines(doc, node))
    if not lines:
        return ""
    return (
        '<details><summary>Source annotations</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
        + escape("\n".join(lines))
        + "</pre></details>"
    )
