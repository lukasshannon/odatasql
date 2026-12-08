"""Read the resource listings exposed by JSON and AtomPub OData service documents."""

from dataclasses import dataclass
from urllib.parse import urlsplit
from xml.etree import ElementTree

from odatasql.http import join_service_url
from odatasql.schema.namespaces import XML_BASE

from .json_input import decode_capture_json


def atom_resources(body: bytes, document_url: str) -> list[dict[str, str]] | None:
    """Resolve collection links against the XML base in scope at each collection."""
    root = ElementTree.fromstring(body)
    app = "{http://www.w3.org/2007/app}"
    workspaces = root.findall(app + "workspace")
    if root.tag != app + "service" or not workspaces:
        return None
    service_base = join_service_url(document_url, root.get(XML_BASE, ""))
    resources = []
    for workspace in workspaces:
        workspace_base = join_service_url(service_base, workspace.get(XML_BASE, ""))
        for collection in workspace.findall(app + "collection"):
            href = collection.get("href")
            if href is None:
                return None
            base = join_service_url(workspace_base, collection.get(XML_BASE, ""))
            resource = {"kind": "EntitySet", "url": href}
            if base:
                resource["resolved_url"] = join_service_url(base, href)
            resources.append(resource)
    return resources


def context_url(entry: dict, base: str) -> str:
    """Resolve the object's OData context against its enclosing base URL."""
    names = [name for name in ("@odata.context", "@context") if name in entry]
    if not names:
        return base
    if len(names) != 1 or not isinstance(entry[names[0]], str):
        raise ValueError("Expected a single context URL")
    return join_service_url(base, entry[names[0]])


@dataclass(frozen=True)
class ResourceListing:
    """Resources observed in the response and whether more pages were advertised."""

    resources: list[dict[str, str]]
    has_continuation: bool = False
    metadata_url: str | None = None
    continuation_url: str | None = None


def service_listing(body: bytes, *, document_url: str = "") -> ResourceListing | None:
    """Read the first listing page, preserving evidence of partial coverage."""
    try:
        document = decode_capture_json(body, "OData service document")
    except ValueError:
        try:
            resources = atom_resources(body, document_url)
            return ResourceListing(resources) if resources is not None else None
        except (ElementTree.ParseError, LookupError, ValueError):
            return None

    if not isinstance(document, dict):
        return None
    if isinstance(document.get("d"), dict):
        names = document["d"].get("EntitySets")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            return None
        return ResourceListing(
            [{"name": name, "kind": "EntitySet"} for name in names],
            "__next" in document["d"],
            continuation_url=continuation_url(document["d"], ("__next",)),
        )
    entries = document.get("value")
    if not isinstance(entries, list):
        return None
    try:
        base = context_url(document, document_url)
    except ValueError:
        return None
    resources = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            return None
        resource = {"name": entry["name"], "kind": entry.get("kind", "EntitySet")}
        if "url" in entry:
            resource["url"] = entry["url"]
        if not all(isinstance(value, str) for value in resource.values()):
            return None
        if "url" in resource:
            try:
                address = join_service_url(context_url(entry, base), resource["url"])
                if urlsplit(address).scheme:
                    resource["resolved_url"] = address
            except ValueError:
                return None
        resources.append(resource)
    next_keys = ("@odata.nextLink", "@nextLink", "odata.nextLink")
    return ResourceListing(
        resources,
        any(key in document for key in next_keys),
        base if any(key in document for key in ("@odata.context", "@context")) else None,
        continuation_url(document, next_keys),
    )


def continuation_url(document: dict, keys: tuple[str, ...]) -> str | None:
    """Accept a single string continuation and leave ambiguous pages unexpanded."""
    links = [document[key] for key in keys if key in document]
    return links[0] if len(links) == 1 and isinstance(links[0], str) and links[0] else None


def advertised_resources(body: bytes, *, document_url: str = "") -> list[dict[str, str]] | None:
    """Return observed resources in document order, or None for an unrecognized response."""
    listing = service_listing(body, document_url=document_url)
    return listing.resources if listing is not None else None
