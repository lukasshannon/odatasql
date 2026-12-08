"""Search local CSDL declarations and summarize entity types, entity sets, and singletons."""

from __future__ import annotations

import argparse
import hashlib
import json
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from odatasql.capture.manifest import METADATA_FILE, metadata_source, read_manifest
from odatasql.csdl import legacy_aliases
from odatasql.schema.metadata import DocumentScope, parse_metadata
from odatasql.schema.namespaces import LEGACY, edm_children, edm_schemas, expand_alias


def inspect_metadata(
    content: str | bytes,
    *,
    tag: str | None = None,
    name: str | None = None,
    metadata_uri: str = "metadata.edmx",
) -> dict[str, Any]:
    """Inventory entity resources and return declarations matching the supplied filters."""
    root = parse_metadata(content, metadata_uri)
    schemas = list(edm_schemas(root))
    if not schemas:
        raise ValueError("No supported EDM schemas in the metadata document.")
    document = DocumentScope(metadata_uri, root)
    counts: Counter[str] = Counter()
    types = []
    sets: list[dict[str, str]] = []
    singletons: list[dict[str, str]] = []
    matches = []
    for schema in schemas:
        namespace = schema.attrib["Namespace"]
        aliases = (
            legacy_aliases(schema) if schema.tag.startswith("{" + LEGACY) else document.aliases
        )
        for entity in edm_children(schema, "EntityType"):
            types.append(namespace + "." + entity.attrib["Name"])
        for container in edm_children(schema, "EntityContainer"):
            container_name = namespace + "." + container.attrib["Name"]
            for kind, type_attribute, inventory in (
                ("EntitySet", "EntityType", sets),
                ("Singleton", "Type", singletons),
            ):
                for resource in edm_children(container, kind):
                    declared = resource.attrib[type_attribute]
                    inventory.append(
                        {
                            "container": container_name,
                            "name": resource.attrib["Name"],
                            "type": declared,
                            "entity_type": expand_alias(declared, aliases),
                        }
                    )

        pending = [(schema, 0)]
        location: list[str] = []
        while pending:
            node, depth = pending.pop()
            kind = node.tag.rpartition("}")[2]
            counts[kind] += 1
            label = node.get("Name")
            del location[depth:]
            location.append(label or kind)
            if (tag or name) and (not tag or kind == tag) and (not name or label == name):
                matches.append(
                    {
                        "schema": namespace,
                        "path": list(location),
                        "tag": kind,
                        "attributes": dict(node.attrib),
                    }
                )
            pending.extend((child, depth + 1) for child in reversed(edm_children(node)))
    return {
        "types": sorted(types),
        "sets": sets,
        "singletons": singletons,
        "element_counts": dict(sorted(counts.items())),
        "matches": matches,
    }


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> None:
    """Print the metadata inventory as JSON."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("metadata", type=Path, help="XML/EDMX file or capture directory")
    parser.add_argument("--tag")
    parser.add_argument("--name")
    args = parser.parse_args(argv)
    try:
        directory = args.metadata.is_dir()
        manifest = read_manifest(args.metadata) if directory else None
        path = args.metadata / METADATA_FILE if directory else args.metadata
        content = path.read_bytes()
        result_status = None
        if manifest is not None:
            _, result_status = metadata_source(
                manifest, hashlib.sha256(content).hexdigest(), len(content)
            )
        result = inspect_metadata(content, tag=args.tag, name=args.name, metadata_uri=str(path))
        if result_status in ("running", "incomplete"):
            result["capture_status"] = result_status
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        parser.exit(1, f"Cannot inspect metadata: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
