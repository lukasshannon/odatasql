"""Survey a service using its XML metadata and declared collection routes."""

from __future__ import annotations

import argparse
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator, Sequence
from contextlib import nullcontext
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from odatasql.http import RequestOptions, add_request_arguments, read_request_options
from odatasql.schema.containers import (
    container_base,
    container_members,
    inherited_members,
    navigation_bindings,
)
from odatasql.schema.metadata import DocumentScope, parse_metadata
from odatasql.schema.namespaces import LEGACY, MODERN, edm_children, edm_schemas, expand_alias

from ..csdl import EntityContainer, EntitySet, legacy_aliases
from .adapters import ADAPTERS
from .client import CaptureClient, StopBackup, Unauthorized, publish, validate_limits
from .manifest import METADATA_FILE
from .metadata_routes import MetadataSurvey
from .service_document import service_listing


def describe(
    element: ET.Element, parent_namespace: str | None = None, preserve_space: bool = False
) -> dict[str, Any]:
    """Describe expanded XML names and character data, omitting element-only indentation."""
    namespace, _, kind = element.tag.rpartition("}")
    namespace = namespace.removeprefix("{")
    item: dict[str, Any] = {"kind": kind, "attributes": element.attrib}
    if namespace != parent_namespace:
        item["namespace"] = namespace
    space = element.get("{http://www.w3.org/XML/1998/namespace}space")
    if space is not None:
        preserve_space = space == "preserve"
    text_content = (
        preserve_space
        or not len(element)
        or any(
            text and text.strip(" \t\r\n")
            for text in (element.text, *(child.tail for child in element))
        )
    )
    if text_content and element.text is not None:
        item["text"] = element.text
    if len(element):
        children = []
        for child in element:
            description = describe(child, namespace, preserve_space)
            if text_content and child.tail is not None:
                description["tail"] = child.tail
            children.append(description)
        item["children"] = children
    return item


def inventory(body: str | bytes, *, metadata_uri: str = "$metadata") -> dict[str, Any]:
    """Describe local schemas and resolve effective resources within each entity container."""
    root = parse_metadata(body, metadata_uri)
    if root.tag not in (f"{{{MODERN}edmx}}Edmx", f"{{{LEGACY}2007/06/edmx}}Edmx"):
        raise ValueError("Expected an OData EDMX XML metadata document.")
    schemas = []
    containers = {}
    types = {}
    document = DocumentScope(metadata_uri, root)
    for schema in edm_schemas(root):
        namespace = schema.attrib["Namespace"]
        schemas.append(describe(schema))
        scope = legacy_aliases(schema) if schema.tag.startswith("{" + LEGACY) else document.aliases
        for entity in edm_children(schema, "EntityType"):
            qualified = namespace + "." + entity.attrib["Name"]
            if qualified in types:
                raise ValueError(f"Duplicate entity type: {qualified}")
            types[qualified] = (entity, scope)
        for container in edm_children(schema, "EntityContainer"):
            qualified = namespace + "." + container.attrib["Name"]
            if qualified in containers:
                raise ValueError(f"Duplicate entity container: {qualified}")
            containers[qualified] = (container, scope)
    if not schemas:
        raise ValueError("Metadata contains no supported XML CSDL schemas.")

    bases = {
        name: container_base(name, container, scope)
        for name, (container, scope) in containers.items()
    }
    sets, singletons = resource_inventory(containers, types, bases, root.get("Version"))
    result = {
        "edmx_version": root.get("Version"),
        "schemas": schemas,
        "entity_sets": sets,
        "singletons": singletons,
    }
    missing = [
        {"container": name, "base": base}
        for name, base in bases.items()
        if base and base not in containers
    ]
    if missing:
        result["unresolved_container_bases"] = missing
    if document.references:
        result["references"] = [
            {"resolved_uri": uri, **describe(ref)} for uri, ref in document.references.items()
        ]
    return result


def resource_inventory(
    containers: dict, types: dict, bases: dict[str, str | None], version: str | None
) -> tuple[list[dict], list[dict]]:
    """Resolve inherited entity sets and singletons with their navigations and bindings."""

    @cache
    def entity_details(qualified: str) -> tuple[set[str], list[str], str]:
        navigation: list[str] = []
        lineage = set()
        while qualified:
            if qualified in lineage:
                raise ValueError(f"Cyclic BaseType for {qualified}")
            lineage.add(qualified)
            if qualified not in types:
                break  # Referenced types may be outside this metadata document.
            entity, scope = types[qualified]
            ns = entity.tag.removesuffix("EntityType")
            navigation.extend(n.attrib["Name"] for n in entity.findall(ns + "NavigationProperty"))
            qualified = expand_alias(entity.get("BaseType", ""), scope)
        return lineage, navigation, qualified

    declarations = {
        name: container_members(name, element) for name, (element, _) in containers.items()
    }
    parsed = {
        name: EntityContainer.from_element(element, version=version)
        for name, (element, _) in containers.items()
    }
    sets: list[dict] = []
    singletons: list[dict] = []
    for name, (container, _) in containers.items():
        default = container.get(
            f"{{{LEGACY}2007/08/dataservices/metadata}}IsDefaultEntityContainer"
        )
        effective: dict[str, dict[str, dict]] = {"EntitySet": {}, "Singleton": {}}
        for owner, label, kind, _ in inherited_members(name, bases, declarations):
            if kind not in ("EntitySet", "Singleton"):
                continue
            resource = parsed[owner].resources[label]
            type_name = resource.entity_type
            assert isinstance(type_name, str)  # XML declarations refer to types by name.
            entity_type = expand_alias(type_name, containers[owner][1])
            lineage, navigation, missing = entity_details(entity_type)
            path = owner + "/" + label
            previous = effective[kind].get(label)
            if previous:
                base = previous["entity_type"]
                if base == entity_type or (not missing and base not in lineage):
                    raise ValueError(
                        f"{path}: incompatible resource override of {previous['declaration']}"
                    )
            row = {
                "container": container.attrib["Name"],
                "container_name": name,
                "name": label,
                "declaration": path,
                "origin": previous["origin"] if previous else path,
                "type": type_name,
                "entity_type": entity_type,
                "navigation": navigation,
                "declared_navigation_bindings": navigation_bindings(path, resource),
            }
            if missing:
                row["unresolved_entity_type"] = missing
            if isinstance(resource, EntitySet):
                row["root_collection"] = len(containers) == 1 or default in ("true", "1")
            else:
                row["nullable"] = resource.nullable
            effective[kind][label] = row
        sets.extend(effective["EntitySet"].values())
        singletons.extend(effective["Singleton"].values())
    return sets, singletons


def service_root(value: str) -> str:
    """Validate a service URL and normalize an optional trailing metadata path."""
    try:
        url = urlsplit(value)
        # urllib validates the port only when the parsed attribute is read.
        _ = url.port
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Use an HTTP(S) service root with a valid host and port."
        ) from exc
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or "?" in value
        or "#" in value
        or "\\" in value
    ):
        raise argparse.ArgumentTypeError(
            "Use an HTTP(S) service root without embedded credentials, query or fragment."
        )
    return value.rstrip("/").removesuffix("/$metadata").rstrip("/")


def capture(client: CaptureClient, mode: str) -> None:
    """Save verified XML metadata, inventory it, then survey the requested routes."""
    report = MetadataSurvey(client) if mode == "full" else None
    try:
        capture_routes(client, mode, report)
    except BaseException:
        if report is not None:
            try:
                report.write()
            except OSError as error:
                client.context["metadata_report_write_error"] = type(error).__name__
        raise
    if report is not None:
        report.write()


def capture_routes(client: CaptureClient, mode: str, report: MetadataSurvey | None) -> None:
    """Capture the entry model before checking advertised or adapter routes."""
    url = client.base + "/$metadata"
    with report.record_requests("entry_metadata", url) if report else nullcontext():
        metadata, schema = capture_entry(client)
    if report is not None:
        report.routes[url]["format"] = "edmx"
        report.add_references(parse_metadata(metadata.content, url), url)
        report.add_links(metadata, url)
    else:
        client.enrich(schema)
    survey(client, mode, schema, report)


def capture_entry(client: CaptureClient) -> tuple[requests.Response, dict]:
    """Save the original XML and inventory, then return them for route discovery."""
    metadata = client.get(
        "metadata", "/$metadata", headers={"Accept": "application/xml"}, save=False
    )
    if metadata.status_code != 200:
        raise ValueError(f"$metadata returned HTTP {metadata.status_code}.")
    record = client.manifest[-1]
    schema = inventory(metadata.content, metadata_uri=record["url"])
    path = client.out / METADATA_FILE
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(metadata.content)
    record.update(
        file=METADATA_FILE,
        saved="raw",
        saved_bytes=len(metadata.content),
        saved_sha256=record["sha256"],
    )
    client.checkpoint()
    client.write("schema.json", schema)
    return metadata, schema


def planned_probes(collections: Iterable[dict]) -> Iterator[dict]:
    """Plan probes for named root collections with unambiguous routes."""
    for collection in collections:
        probe = {
            key: collection[key] for key in ("name", "container", "container_name", "declaration")
        }
        if collection["root_collection"] and collection["name"].isidentifier():
            probe.update(
                state="pending",
                planned_navigation=[n for n in collection["navigation"] if n.isidentifier()],
            )
        else:
            probe.update(state="skipped", skipped="No unambiguous root collection route.")
        yield probe


def survey(
    client: CaptureClient, mode: str, schema: dict, report: MetadataSurvey | None = None
) -> None:
    """Checkpoint route observations as the service survey progresses."""
    probes = list(planned_probes(schema["entity_sets"])) if mode == "full" else []
    summary: dict[str, Any] = {
        "mode": mode,
        "survey_status": "running",
        "service_document_status": None,
        "declared_sets": len({entry["declaration"] for entry in schema["entity_sets"]}),
        "declared_singletons": len({entry["declaration"] for entry in schema["singletons"]}),
        "probes": probes,
    }

    def get(
        label: str, path: str, *, headers: dict[str, str] | None = None, save: bool = False
    ) -> requests.Response:
        summary["current_request"] = {
            "label": label,
            "path": path,
            "manifest_offset": len(client.manifest),
        }
        client.write("summary.json", summary)
        response = client.get(label, path, headers=headers, save=save, save_status=200)
        del summary["current_request"]
        return response

    try:
        url = client.base + "/"
        with report.record_requests("service_document", url) if report else nullcontext():
            service = get(
                "service",
                "/",
                headers={"Accept": "application/json, application/atomsvc+xml;q=0.8"},
                save=True,
            )
        summary["service_document_status"] = service.status_code
        if service.status_code == 200:
            listing = service_listing(service.content, document_url=url)
            if report is not None:
                report.add_links(service, url)
                if listing is not None:
                    report.add_listing(listing, url)
                else:
                    report.routes[url]["reason"] = "unrecognized_service_document"
            resources = listing.resources if listing else None
            partial = bool(listing and listing.has_continuation)
            if partial:
                summary["service_document_has_continuation"] = True
            summary["advertised_resources"] = resources
            if resources is not None and all("name" in resource for resource in resources):
                names = {
                    resource["name"] for resource in resources if resource["kind"] == "EntitySet"
                }
                for probe in probes:
                    if probe["state"] == "pending" and (probe["name"] in names or not partial):
                        probe["listed_in_service_document"] = probe["name"] in names

        if report is not None:
            client.write("summary.json", summary)
            for route in client.metadata_routes(schema):
                report.add(route, url, "adapter_route")
            if "adapter" in client.context:
                with report.record_requests("adapter"):
                    client.enrich(schema)
            report.run()

        for probe in probes:
            if probe["state"] == "skipped":
                continue
            probe["state"] = "active"
            name = probe["name"]
            route = "/" + quote(name, safe="") + "?$top=0"
            probe["status"] = get(name, route).status_code
            if probe["status"] != 200:
                probe["state"] = "http_error"
                continue
            probe["navigation"] = statuses = {}
            for nav in probe["planned_navigation"]:
                statuses[nav] = get(
                    f"{name}.{nav}", route + "&$expand=" + quote(nav, safe="")
                ).status_code
            probe["state"] = (
                "complete" if all(code == 200 for code in statuses.values()) else "http_error"
            )
    except BaseException:
        summary["survey_status"] = "incomplete"
        if "current_request" in summary:
            current = summary["current_request"]
            attempts = client.manifest[current["manifest_offset"] :]
            current["recorded_attempts"] = len(attempts)
            if attempts:
                current["last_status"] = attempts[-1]["status"]
                for field in ("error", "capture_error"):
                    if field in attempts[-1]:
                        current[field] = attempts[-1][field]
        for probe in probes:
            if probe["state"] == "active":
                probe["state"] = "interrupted"
        try:
            client.write("summary.json", summary)
        except OSError as write_error:
            client.context["summary_write_error"] = type(write_error).__name__
        raise
    else:
        summary["survey_status"] = "complete"
        client.write("summary.json", summary)


def capture_service(
    service_url: str,
    out: Path,
    *,
    mode: str,
    delay: float,
    max_requests: int,
    token: str = "",
    adapter: str | None = None,
    request_options: RequestOptions | None = None,
) -> Path:
    """Survey a service in staging and publish the capture when the survey completes."""
    if mode not in ("check", "full"):
        raise ValueError("Capture mode must be check or full.")
    validate_limits(delay, max_requests)
    try:
        service_url = service_root(service_url)
    except argparse.ArgumentTypeError as exc:
        raise ValueError(str(exc)) from exc
    out = out.resolve()
    if out.exists() and not (out.is_dir() and (out / "manifest.json").is_file()):
        raise ValueError("Choose a new output directory or a previous capture.")
    if adapter is not None and adapter not in ADAPTERS:
        raise ValueError(f"Unknown capture adapter: {adapter}")
    if token and request_options is not None:
        raise ValueError("Supply credentials through token or request_options.")
    options = request_options or RequestOptions(token)
    options.values()
    client_type = ADAPTERS[adapter] if adapter else CaptureClient
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=out.name + ".incomplete-", dir=out.parent))
    client = client_type(service_url, staging, delay, max_requests)
    if adapter:
        client.context["adapter"] = adapter
    try:
        client.configure(options)
        capture(client, mode)
        client.checkpoint("complete")
    except (
        KeyboardInterrupt,
        OSError,
        ValueError,
        KeyError,
        ET.ParseError,
        Unauthorized,
        StopBackup,
    ) as exc:
        recovery = f"Partial capture: {staging}"
        try:
            client.checkpoint("incomplete")
        except OSError:
            recovery += ". Could not mark the manifest incomplete."
        if isinstance(exc, KeyboardInterrupt):
            raise KeyboardInterrupt(f"Capture interrupted. {recovery}") from exc
        reason = f"Capture failed ({type(exc).__name__})." if isinstance(exc, OSError) else str(exc)
        raise RuntimeError(f"{options.redact(reason)} {recovery}") from None
    else:
        try:
            publish(staging, out)
        except OSError as exc:
            raise RuntimeError(
                f"Could not publish to {out}: {exc}. Completed capture: {staging}"
            ) from exc
    finally:
        client.session.close()
    return out


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> None:
    """Parse capture options and publish the resulting service snapshot."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument(
        "--service-url", required=True, type=service_root, help="service root or $metadata URL"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("captures/service"),
        help="capture directory to pass to the compile command (default: %(default)s)",
    )
    parser.add_argument(
        "--mode",
        choices=("check", "full"),
        default="full",
        help=(
            "Use check to capture the schema metadata and service document. "
            "Use full to follow metadata links, write metadata-report.json, and probe eligible "
            "entity sets and navigation properties with $top=0 (default: %(default)s)"
        ),
    )
    parser.add_argument(
        "--adapter", choices=sorted(ADAPTERS), help="enrich the metadata in either capture mode"
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=2,
        help="minimum wait in seconds before each HTTP attempt (at least 1, default: %(default)s)",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=2000,
        help="request budget including retries (default: %(default)s)",
    )
    add_request_arguments(parser)
    args = parser.parse_args(argv)
    try:
        validate_limits(args.delay, args.max_requests)
        options = read_request_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        out = capture_service(
            args.service_url,
            args.out,
            mode=args.mode,
            delay=args.delay,
            max_requests=args.max_requests,
            request_options=options,
            adapter=args.adapter,
        )
    except KeyboardInterrupt as exc:
        parser.exit(130, f"{exc}\n")
    except ValueError as exc:
        parser.error(str(exc))
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    print(out)
