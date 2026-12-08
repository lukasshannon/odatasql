"""Discover metadata routes and record their results during a full capture."""

from __future__ import annotations

import hashlib
import re
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import unquote, urlsplit, urlunsplit
from xml.etree.ElementTree import Element, ParseError

import requests

from odatasql.http import join_service_url
from odatasql.schema.metadata import EDMX, DocumentScope, parse_metadata
from odatasql.schema.namespaces import edm_schemas

from .client import CaptureClient, MetadataRequestFailed, RequestBudgetReached, origin
from .json_input import decode_capture_json
from .manifest import METADATA_REPORT
from .service_document import ResourceListing, service_listing


class MetadataSurvey:
    """Check each discovered URL once and retain the evidence for every discovery."""

    def __init__(self, client: CaptureClient) -> None:
        self.client = client
        self.routes: dict[str, dict] = {}
        self.pending: deque[str] = deque()
        self.refusals: list[dict] = []
        self.core_checks: list[dict] = []
        self.adapter_status = "pending" if "adapter" in client.context else None
        self.adapter_error: str | None = None
        self.discovery_status = "incomplete"

    @contextmanager
    def record_requests(self, kind: str, url: str | None = None) -> Iterator[None]:
        """Include existing entry, service-document and adapter requests in the report."""
        start = len(self.client.manifest)
        error = None
        try:
            yield
        except BaseException as exc:
            error = type(exc).__name__
            if kind == "adapter":
                self.adapter_status = "incomplete"
                self.adapter_error = error
            raise
        else:
            if kind == "adapter":
                self.adapter_status = "complete"
        finally:
            end = len(self.client.manifest)
            offsets = [
                index
                for index in range(start, end)
                if self.client.manifest[index].get("attempt") == 1
            ]
            for first, last in zip(offsets, [*offsets[1:], end]):
                records = self.client.manifest[first:last]
                check = {"url": records[0]["url"], "sources": [{"kind": kind}], "state": "checked"}
                self.record_attempts(check, first, last)
                if error and url is not None and check["state"] == "fetched":
                    check.update(state="processing_error", error=error)
                self.core_checks.append(check)
            if url is not None:
                if offsets:
                    check = self.core_checks[-1]
                else:
                    check = {
                        "url": url,
                        "sources": [{"kind": kind}],
                        "state": "not_checked",
                        "attempts": [],
                    }
                    if error:
                        check["error"] = error
                    self.core_checks.append(check)
                if previous := self.routes.get(url):
                    check["sources"].extend(previous["sources"])
                self.routes[url] = check

    def add(self, link: str, source: str, kind: str) -> None:
        """Resolve a link against its source and coalesce duplicate requests."""
        evidence = {"kind": kind, "from": source}
        try:
            if re.search(r"[\x00-\x20\x7f\\]", link):
                raise ValueError
            url = join_service_url(source, link)
            parts = urlsplit(url)
            if (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or parts.username is not None
                or parts.fragment
                or self.client.options.redact(unquote(url)) != unquote(url)
            ):
                raise ValueError
            target_origin = origin(url)
            requests.Request("GET", url).prepare()
        except (ValueError, requests.RequestException):
            self.refusals.append(
                {
                    "sources": [evidence],
                    "state": "not_checked",
                    "reason": "invalid_or_credential_bearing_url",
                }
            )
            return
        if url in self.routes:
            sources = self.routes[url]["sources"]
            if evidence not in sources:
                sources.append(evidence)
            return
        if origin(source) != origin(self.client.base) and target_origin == origin(self.client.base):
            self.refusals.append(
                {
                    "url": url,
                    "sources": [evidence],
                    "state": "not_checked",
                    "reason": "external_link_to_service_origin",
                }
            )
            return
        self.routes[url] = {
            "url": url,
            "sources": [evidence],
            "state": "pending",
            "credential_scope": (
                "service" if target_origin == origin(self.client.base) else "anonymous"
            ),
            "attempts": [],
        }
        self.pending.append(url)

    def add_references(self, root: Element, url: str) -> None:
        """Queue validated EDMX references using the same resolution as the compiler."""
        for target in DocumentScope(url, root).references:
            self.add(target, url, "edmx_reference")

    def add_links(self, response: requests.Response, url: str) -> None:
        """Read explicit metadata relations from an HTTP Link header."""
        for link in requests.utils.parse_header_links(response.headers.get("Link", "")):
            relations = link.get("rel", "").lower().split()
            if "anchor" not in link and {"describedby", "service-desc"}.intersection(relations):
                self.add(link["url"], url, "http_link")

    def add_listing(self, listing: ResourceListing, url: str) -> None:
        """Queue advertised metadata, related service documents and listing continuations."""
        if listing.metadata_url:
            self.add(listing.metadata_url, url, "service_context")
        for resource in listing.resources:
            target = resource.get("resolved_url") or resource.get("url")
            if target is None:
                continue
            if resource["kind"] in {"Metadata", "ServiceMetadata"}:
                self.add(target, url, "service_metadata")
            elif resource["kind"] == "ServiceDocument":
                self.add(target, url, "service_document_link")
        if listing.continuation_url:
            self.add(listing.continuation_url, url, "service_document_page")
        elif listing.has_continuation:
            self.refusals.append(
                {
                    "sources": [{"kind": "service_document_page", "from": url}],
                    "state": "not_checked",
                    "reason": "invalid_continuation",
                }
            )

    def record_attempts(self, check: dict, start: int, end: int) -> None:
        """Link one logical check to its zero-based manifest attempt indices."""
        check["attempts"] = list(range(start, end))
        if start == end:
            return
        last = self.client.manifest[end - 1]
        check["status"] = last.get("status")
        for field in ("file", "saved_sha256", "error", "capture_error"):
            if last.get(field) is not None:
                check[field] = last[field]
        if check["status"] == 200:
            check["state"] = "fetched"
        elif check["status"] is None:
            check["state"] = "network_error"
        else:
            check["state"] = "http_error"
            if 300 <= check["status"] < 400:
                check["reason"] = "redirect_not_followed"

    def inspect_body(self, response: requests.Response, url: str, check: dict) -> None:
        """Save usable EDMX and discover further references in XML or JSON CSDL."""
        kinds = {source["kind"] for source in check["sources"]}
        if kinds & {"service_document_link", "service_document_page"}:
            listing = service_listing(response.content, document_url=url)
            if listing is not None:
                check["format"] = "service_document"
                self.add_listing(listing, url)
                if listing.metadata_url is None and "service_document_link" in kinds:
                    parts = urlsplit(url)
                    address = parts._replace(path=parts.path.rstrip("/") + "/$metadata", query="")
                    self.add(urlunsplit(address), url, "related_service_metadata")
                return
            check["reason"] = "unrecognized_service_document"
        root: Element | None
        try:
            root = parse_metadata(response.content, url)
            if root.tag == EDMX + "Edmx" and next(edm_schemas(root), None) is not None:
                self.add_references(root, url)
            else:
                root = None
        except (KeyError, ParseError, ValueError):
            root = None
        if root is not None:
            check["format"] = "edmx"
            label = "references/" + hashlib.sha256(url.encode()).hexdigest()
            file = self.client.save(label, response, response.content)
            record = self.client.manifest[-1]
            record.update(
                file=file,
                saved="raw",
                saved_bytes=record["bytes"],
                saved_sha256=record["sha256"],
                csdl_uri=url,
            )
            self.client.checkpoint()
            return
        try:
            document = decode_capture_json(response.content, "Metadata route")
        except ValueError:
            return
        if isinstance(document, dict) and document.get("$Version") in ("4.0", "4.01", "4.02"):
            check["format"] = "json_csdl"
            references = document.get("$Reference", {})
            if isinstance(references, dict):
                for target in references:
                    self.add(target, url, "json_csdl_reference")

    def run(self) -> None:
        """Drain discovered URLs while honoring the shared capture budget and retry delay."""
        while self.pending:
            url = self.pending.popleft()
            check = self.routes[url]
            if check["state"] != "pending":
                continue
            start = len(self.client.manifest)
            try:
                response = self.client.get_metadata(url)
                if response.status_code == 200:
                    self.add_links(response, url)
                    self.inspect_body(response, url, check)
            except MetadataRequestFailed:
                pass
            except RequestBudgetReached:
                check["reason"] = "request_budget_reached"
                raise
            except BaseException:
                check["reason"] = "interrupted"
                raise
            finally:
                self.record_attempts(check, start, len(self.client.manifest))
                if check.get("reason") in {"interrupted", "request_budget_reached"}:
                    check["state"] = "interrupted"
        self.discovery_status = "complete"

    def write(self) -> None:
        """Write successful, failed and pending checks without copying response content."""
        checks = [
            *self.core_checks,
            *(check for check in self.routes.values() if "credential_scope" in check),
            *self.refusals,
        ]
        for check in checks:
            if (
                check["state"] == "fetched"
                and any(source["kind"] == "edmx_reference" for source in check["sources"])
                and check.get("format") != "edmx"
            ):
                check["state"] = "unsupported_metadata"
                check["reason"] = (
                    "json_csdl_requires_xml_for_compilation"
                    if check.get("format") == "json_csdl"
                    else "expected_valid_edmx"
                )
        self.client.write(
            METADATA_REPORT,
            {
                "discovery_status": self.discovery_status,
                "adapter": self.client.context.get("adapter"),
                "adapter_status": self.adapter_status,
                "adapter_error": self.adapter_error,
                "checks": checks,
            },
        )
