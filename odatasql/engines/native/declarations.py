"""Trace physical columns back to property declarations and external annotations."""

from odatasql.provenance.source import split_name
from odatasql.schema.namespaces import EDM

STORE_NAMES = {"storetype", "storetypename", "columntype", "databasetype", "dbtype"}


class Declarations:
    """Resolve an EDM path through structured values, collections and base types."""

    def __init__(self, source: dict) -> None:
        self.documents = source["documents"]
        self.targets = source["targets"]
        self.aliases = {
            schema["alias"]: schema["namespace"]
            for doc in self.documents
            for schema in doc["schemas"]
            if schema["alias"]
        }

    def qualified(self, name: str) -> str:
        """Expand a model alias without changing an already resolved name."""
        if name.startswith("Collection("):
            name = name[11:-1]
        prefix, dot, local = name.partition(".")
        return name if name in self.targets else self.aliases.get(prefix, prefix) + dot + local

    def attributes(self, path: str, kinds: set[str]) -> dict:
        """Ignore out-of-line annotations when looking up the type of a declaration."""
        for ref in self.targets.get(path, []):
            node = self.documents[ref["document"]]["nodes"][ref["node"]]
            namespace, kind = split_name(node["name"])
            if namespace in EDM and kind in kinds:
                return node["attributes"]
        return {}

    def resolve(self, entity: str, path: str) -> str | None:
        """Find the declaring type of a leaf property, excluding synthetic fields."""
        owner = entity
        for part in path.split("/"):
            visited = set()
            while owner and owner not in visited:
                visited.add(owner)
                target = f"{owner}/{part}"
                field = self.attributes(target, {"Property"})
                if field:
                    owner = self.qualified(field.get("Type", "Edm.String"))
                    break
                parent = self.attributes(owner, {"EntityType", "ComplexType"})
                owner = self.qualified(parent.get("BaseType", ""))
            else:
                return None
        return target

    def attach(self, col: dict, entity: str, path: str) -> None:
        """Merge explicit type hints as evidence only, keeping conflicting spellings."""
        target = self.resolve(entity, path)
        refs = self.targets.get(target, []) if target else []
        col["declarations"] = refs
        if target:
            col["evidence"].append(target)
        hints = set(col["source_store"]["types"])
        for ref in refs:
            nodes = self.documents[ref["document"]]["nodes"]
            node = nodes[ref["node"]]
            for index in node.get("annotations", {}).get("elements", []):
                annotation = nodes[index]
                namespace, kind = split_name(annotation["name"])
                attrs = annotation["attributes"]
                if (
                    namespace not in EDM
                    or kind != "Annotation"
                    or attrs.get("Term", "").rsplit(".", 1)[-1].casefold() not in STORE_NAMES
                ):
                    continue
                hints.add(attrs.get("String", "").strip())
                for child in annotation["children"]:
                    if nodes[child]["name"] == f"{{{namespace}}}String":
                        hints.add(nodes[child].get("text", "").strip())
        hints.discard("")
        col["source_store"] = {
            "status": "observed" if len(hints) == 1 else "conflicting" if hints else "unknown",
            "types": sorted(hints),
        }
