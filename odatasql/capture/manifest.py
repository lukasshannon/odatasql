"""Read the captured metadata's origin and verify the bytes used by offline consumers."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import edm_children

from .json_input import decode_capture_json

CHOICE_FILE = "choices.json"
METADATA_FILE = "raw/metadata.xml"
METADATA_REPORT = "metadata-report.json"


def read_manifest(directory: Path) -> dict | None:
    """Read one manifest snapshot for all inputs used by this compilation."""
    try:
        raw = (directory / "manifest.json").read_bytes()
    except FileNotFoundError:
        return None
    data = decode_capture_json(raw, "manifest.json")
    if not isinstance(data, dict):
        raise ValueError("Invalid capture request manifest")
    return data


def metadata_source(data: dict | None, digest: str, size: int) -> tuple[str | None, str | None]:
    """Verify saved metadata against the capture manifest and return its request URL and run status."""
    if data is None:
        return None, None  # Older or manually assembled input directory.
    requests = data.get("requests")
    if not isinstance(requests, list) or not all(isinstance(r, dict) for r in requests):
        raise ValueError("Invalid capture request manifest")
    matches = []
    for record in requests:
        if (
            record.get("status") != 200
            or record.get("method") != "GET"
            or record.get("label") != "metadata"
        ):
            continue
        url = record.get("url")
        parts = urlsplit(url) if isinstance(url, str) else None
        # Early snapshots could record the successful request before recording
        # the saved file. Its response hash can still verify the original XML.
        if record.get("file") is None:
            if parts is None or not parts.path.endswith("/$metadata") or parts.query:
                continue
        elif record["file"] != METADATA_FILE:
            continue
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
        ):
            raise ValueError("Invalid metadata URL in capture manifest")
        matches.append(record)
    if len(matches) != 1:
        raise ValueError("Capture manifest must identify one successful metadata response")
    (record,) = matches
    if record.get("sha256") != digest or record.get("bytes", size) != size:
        raise ValueError("Metadata differs from the response recorded in the capture manifest")
    if record.get("file") == METADATA_FILE:
        if record.get("saved_sha256", digest) != digest or record.get("saved_bytes", size) != size:
            raise ValueError("Metadata differs from the file recorded in the capture manifest")
    status = data.get("run_status")
    if "run_status" in data and status not in ("running", "complete", "incomplete"):
        raise ValueError(f"Invalid run_status in capture manifest: {status!r}")
    return record["url"], status


def captured_choices(directory: Path, manifest: dict | None) -> tuple[dict, str | None]:
    """Load an adapter's published choice catalog only after checking the capture digest."""
    path = directory / CHOICE_FILE
    manifest = manifest or {}
    expected = manifest.get("choice_sha256")
    if manifest.get("adapter") == "dataverse" and expected is None:
        raise ValueError("Dataverse capture manifest is missing its choice digest")
    if expected is None and not path.exists():
        return {}, None
    if not path.is_file() or expected == "pending":
        raise ValueError("Capture has incomplete choice metadata")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected:
        raise ValueError("Choice metadata differs from the capture manifest")
    catalog = decode_capture_json(raw, CHOICE_FILE)
    if not isinstance(catalog, dict):
        raise ValueError("Expected a choice catalog keyed by entity and property")
    return catalog, digest


def captured_references(directory: Path, manifest: dict | None) -> dict[str, bytes]:
    """Read automatically captured EDMX only from verified, confined manifest entries."""
    references: dict[str, bytes] = {}
    if manifest is None:
        return references
    for record in manifest["requests"]:
        if "csdl_uri" not in record:
            continue
        uri = record["csdl_uri"]
        filename = record.get("file")
        if (
            record.get("label") != "metadata-route"
            or record.get("method") != "GET"
            or record.get("status") != 200
            or record.get("saved") != "raw"
            or not isinstance(uri, str)
            or uri in references
            or not isinstance(filename, str)
            or not filename.startswith("raw/")
        ):
            raise ValueError("Invalid CSDL reference in capture manifest")
        path = directory / filename
        raw_dir = directory / "raw"
        if (
            not path.resolve().is_relative_to(raw_dir.resolve())
            or not path.resolve().is_relative_to(directory.resolve())
            or path.is_symlink()
            or not path.is_file()
        ):
            raise ValueError(f"Missing or unsafe captured CSDL reference: {uri}")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest != record.get("sha256") or digest != record.get("saved_sha256"):
            raise ValueError(f"Captured CSDL reference differs from the manifest: {uri}")
        if len(data) != record.get("bytes") or len(data) != record.get("saved_bytes"):
            raise ValueError(f"Captured CSDL reference length differs from the manifest: {uri}")
        references[uri] = data
    return references


def choice_inventory(
    manifest: dict | None, schemas: Iterable[Element]
) -> dict[str, list[str]] | None:
    """Read the optional table coverage recorded by newer Dataverse captures."""
    if not manifest or manifest.get("adapter") != "dataverse" or "choice_inventory" not in manifest:
        return None
    inventory = manifest["choice_inventory"]
    result = {}
    seen: set[str] = set()
    for key in ("matched_entity_sets", "unmatched_entity_sets"):
        names = inventory.get(key) if isinstance(inventory, dict) else None
        if not isinstance(names, list) or not all(isinstance(name, str) and name for name in names):
            raise ValueError(f"Invalid Dataverse choice_inventory.{key}")
        if len(set(names)) != len(names) or seen.intersection(names):
            raise ValueError("Repeated entity set in Dataverse choice_inventory")
        seen.update(names)
        result[key] = sorted(names)
    declared = {
        entity_set.attrib["Name"]
        for schema in schemas
        for entity_set in edm_children(schema, "EntityContainer/EntitySet")
    }
    if declared != seen:
        differences = []
        if missing := declared - seen:
            differences.append("missing " + ", ".join(sorted(missing)))
        if unexpected := seen - declared:
            differences.append("unexpected " + ", ".join(sorted(unexpected)))
        raise ValueError(
            "Choice inventory differs from captured EDMX entity sets ("
            + "; ".join(differences)
            + ")"
        )
    return result
