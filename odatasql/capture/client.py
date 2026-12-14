"""HTTP capture with bounded retries, redacted manifests and staged output."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests

from .._files import rename_directory
from ..http import MAX_RETRY_WAIT, RequestOptions
from ..provenance.evidence import body_signals, header_signals

LOGGER = logging.getLogger(__name__)
RETRY_STATUSES = {429, 502, 503, 504}
SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key"}


class Unauthorized(RuntimeError):
    """Raised when the token is rejected, so the run stops instead of guessing."""


class StopBackup(RuntimeError):
    """Stop politely on repeated service failures or a request budget limit."""


class RequestBudgetReached(StopBackup):
    """No more HTTP attempts are allowed in this capture."""


class MetadataRequestFailed(RuntimeError):
    """An optional metadata request exhausted its network retries."""


def origin(url: str) -> tuple[str, str | None, int]:
    """Return the HTTP origin, treating explicit default ports as equivalent."""
    parts = urlsplit(url)
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname, port


def retry_after(value: str | None) -> float:
    """Convert a Retry-After delay or HTTP date to nonnegative seconds."""
    if not value:
        return 0
    value = value.strip(" \t")
    if re.fullmatch(r"[0-9]+", value):
        seconds = float(value)
        return min(seconds, MAX_RETRY_WAIT)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            # HTTP's historical asctime format denotes UTC without a zone suffix.
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def validate_limits(delay: float, max_requests: int) -> None:
    """Check the delay and request budget before allocating capture resources."""
    if not math.isfinite(delay) or delay < 1:
        raise ValueError("Use a delay of at least one second.")
    if type(max_requests) is not int or max_requests < 1:
        raise ValueError("Use a positive integer request budget.")


class CaptureClient:
    """A read-only OData crawler that records every request it makes."""

    capture_metadata: Mapping[str, str] = {}

    def __init__(self, base: str, out: Path, delay: float, max_requests: int) -> None:
        self.base = base.rstrip("/")
        self.out = out
        validate_limits(delay, max_requests)
        self.delay = delay
        self.max_requests = max_requests
        self.failures = 0
        self.cooldown = 0
        self.started = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.session = requests.Session()
        self.session.trust_env = False
        self.options = RequestOptions()
        self.custom_headers: dict[str, str] = {}
        self.context: dict[str, object] = {"service_url": self.base, **self.capture_metadata}
        self.manifest: list[dict] = []
        self.hashes: dict[str, str] = {}

    def response_message(self, response: requests.Response) -> str | None:
        """Hook for including a redacted service message in a manifest entry."""
        return None

    def checkpoint(self, status: str = "running") -> None:
        """Persist the current request history and capture status."""
        self.write(
            "manifest.json",
            {
                **self.context,
                "started": self.started,
                "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "run_status": status,
                "requests": self.manifest,
            },
        )

    metadata_collections: frozenset[str] = frozenset()

    def enrich(self, schema: dict) -> None:
        """Allow a selected service adapter to save additional metadata before the route survey."""

    def metadata_routes(self, schema: dict) -> tuple[str, ...]:
        """Declare optional metadata GET routes relative to the service root."""
        return ()

    def configure(self, options: RequestOptions) -> None:
        """Apply request options while excluding custom headers from the manifest."""
        options.configure(self.session)
        self.options = options
        self.custom_headers = options.values()

    def safe_headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        """Remove authentication and cookie headers before recording request evidence."""
        hidden = SECRET_HEADERS | {name.lower() for name in self.custom_headers}
        return {k: self.options.redact(v) for k, v in headers.items() if k.lower() not in hidden}

    def safe_url(self, url: str) -> str:
        """Keep the metadata source URL and scrub credentials from query parameters."""
        parts = urlsplit(url)
        return urlunsplit(parts._replace(query=self.options.redact(parts.query)))

    # Requests

    def request(
        self,
        label: str,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        save: bool | Callable[[requests.Response], bytes] = True,
        save_status: int | None = None,
        metadata_session: requests.Session | None = None,
    ) -> requests.Response:
        """
        Send a read-only request and log it; returns the response.

        `save` may be False to skip the raw body (the caller saves a reduced
        form), or a callable that returns the bytes to save instead. Set
        `save_status` to persist only responses with that HTTP status.
        """
        refusal = None
        if method not in ("GET", "HEAD", "OPTIONS"):
            refusal = "Only GET, HEAD and OPTIONS are allowed."
        if metadata_session is None and (
            not path.startswith("/") or path.startswith("//") or urlsplit(path).fragment
        ):
            refusal = "Only local API paths without fragments are allowed."
        query = dict(parse_qsl(urlsplit(path).query, keep_blank_values=True))
        route = urlsplit(path).path
        collection = re.fullmatch(r"/[A-Za-z_][A-Za-z0-9_]*", route)
        if (
            method == "GET"
            and metadata_session is None
            and collection
            and route not in self.metadata_collections
            and query.get("$top") not in {"0", "1"}
        ):
            refusal = "Entity collection requests require $top=0 or $top=1."
        if (
            method == "GET"
            and collection
            and query.get("$top") == "1"
            and not callable(save)
            and save is not False
        ):
            refusal = "Samples must be reduced to structure before saving."
        if query.get("$top") == "1" and "$expand" in query:
            refusal = "Expanded records can exceed the one-record sampling limit."
        url = self.base + path if metadata_session is None else path
        if refusal:
            self.manifest.append(
                {
                    "label": label,
                    "method": method,
                    "url": url,
                    "query_parameters": {
                        key: self.options.redact(value) for key, value in query.items()
                    },
                    "status": None,
                    "refused": refusal,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            self.checkpoint()
            raise ValueError(refusal)
        session = metadata_session if metadata_session is not None else self.session
        for attempt in range(3):
            if len(self.manifest) >= self.max_requests:
                raise RequestBudgetReached(
                    "Request budget reached; the partial manifest has been saved."
                )
            wait_seconds = max(self.delay, self.cooldown)
            try:
                time.sleep(wait_seconds)
            except OverflowError as exc:
                raise StopBackup("Request delay exceeds the platform sleep range.") from exc
            self.cooldown = 0
            request_headers = requests.structures.CaseInsensitiveDict(
                self.custom_headers if session is self.session else {}
            )
            request_headers.update(headers or {})
            prepared = session.prepare_request(
                requests.Request(method, url, headers=request_headers)
            )
            entry = {
                "label": label,
                "attempt": attempt + 1,
                "wait_seconds": wait_seconds,
                "method": method,
                "url": self.safe_url(prepared.url or url),
                "query_parameters": {
                    key: self.options.redact(value) for key, value in query.items()
                },
                "request_headers": self.safe_headers(prepared.headers),
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            try:
                settings: Mapping[str, Any] = (
                    session.merge_environment_settings(url, {}, None, None, None)
                    if session.trust_env
                    else {}
                )
                r = session.send(prepared, timeout=(15, 60), allow_redirects=False, **settings)
            except requests.RequestException as e:
                # Exception strings can contain credentials; record only the class.
                entry.update(status=None, error=type(e).__name__, file=None)
                self.manifest.append(entry)
                self.checkpoint()
                if metadata_session is None:
                    self.failures += 1
                    if self.failures >= 3:
                        raise StopBackup(
                            "Three consecutive network/service failures; stopping."
                        ) from None
                self.cooldown = max(10 * 2**attempt, self.delay)
                continue
            response_headers = self.safe_headers(r.headers)
            entry.update(
                status=r.status_code,
                content_type=(
                    self.options.redact(r.headers["Content-Type"])
                    if "Content-Type" in r.headers
                    else None
                ),
                bytes=len(r.content),
                sha256=hashlib.sha256(r.content).hexdigest(),
                response_headers=response_headers,
                file=None,
                saved=None,
                saved_bytes=0,
                saved_sha256=None,
            )
            try:
                if session is self.session:
                    signals = header_signals(response_headers)
                    if r.status_code >= 400 or "$top" in query:
                        signals.update(body_signals(r.content, error=r.status_code >= 400))
                    if signals:
                        entry["signals"] = sorted(signals)
                else:
                    entry["external_metadata"] = True
                entry["message"] = self.response_message(r)
                if save is not False and (save_status is None or r.status_code == save_status):
                    body = save(r) if callable(save) else r.content
                    output_label = (
                        label
                        if attempt == 0 or save_status is not None
                        else f"{label}.attempt-{attempt + 1}"
                    )
                    file = self.save(output_label, r, body)
                    if file is not None:
                        digest = (
                            hashlib.sha256(body).hexdigest() if callable(save) else entry["sha256"]
                        )
                        entry.update(
                            file=file,
                            saved="structure" if callable(save) else "raw",
                            saved_bytes=len(body),
                            saved_sha256=digest,
                        )
            except (Exception, KeyboardInterrupt) as exc:
                # Callbacks and filesystem errors can contain private content or paths.
                entry["capture_error"] = type(exc).__name__
                raise
            finally:
                self.manifest.append(entry)
                self.checkpoint()
            LOGGER.info("%s %s %s", r.status_code, method, self.options.redact(path))
            if metadata_session is None:
                if r.status_code == 401:
                    raise Unauthorized(f"{label}: HTTP 401. The token is expired or refused.")
                self.failures = self.failures + 1 if r.status_code >= 500 else 0
                if self.failures >= 3:
                    raise StopBackup("Three consecutive network/service failures; stopping.")
            if r.status_code == 429 or r.status_code >= 500:
                self.cooldown = min(
                    MAX_RETRY_WAIT, max(10 * 2**attempt, retry_after(r.headers.get("Retry-After")))
                )
            if r.status_code not in RETRY_STATUSES:
                return r
            if attempt == 2:
                if metadata_session is not None:
                    return r
                raise StopBackup(f"{label}: repeated HTTP {r.status_code}; stopping.")
        if metadata_session is not None:
            raise MetadataRequestFailed("Metadata network retries exhausted.")
        raise StopBackup(f"{label}: repeated network failures; stopping.")

    def get_metadata(self, url: str) -> requests.Response:
        """Check a discovered metadata URL without sending service credentials off-origin."""
        headers = {
            "Accept": "application/xml, application/json;q=0.9, application/atomsvc+xml;q=0.8"
        }
        if origin(url) == origin(self.base):
            return self.get(
                "metadata-route", url, headers=headers, save=False, metadata_session=self.session
            )
        with requests.Session() as anonymous:
            anonymous.trust_env = False
            return self.get(
                "metadata-route", url, headers=headers, save=False, metadata_session=anonymous
            )

    def save(self, label: str, r: requests.Response, body: bytes) -> str | None:
        """Write a body once; identical bodies share the first file written."""
        if not body:
            return None
        digest = hashlib.sha256(body).hexdigest()
        if digest in self.hashes:
            return self.hashes[digest]
        suffix = extension(r)
        raw = self.out / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        path = self.out / ("raw/" + re.sub(r"[^A-Za-z0-9._/-]+", "_", label) + suffix)
        if not path.resolve().is_relative_to(raw.resolve()):
            raise ValueError("Output path escapes the raw directory.")

        # The filesystem decides which labels collide, including case aliases.
        # A fallback name can itself have been used as a label on a previous request.
        for index in count():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                stream = path.open("xb")
                break
            except (FileExistsError, NotADirectoryError):
                serial = f"-{index}" if index else ""
                path = raw / f"{digest}{serial}{suffix}"

        try:
            with stream:
                stream.write(body)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        name = path.relative_to(self.out).as_posix()
        self.hashes[digest] = name
        return name

    def get(self, label: str, path: str, **kwargs: Any) -> requests.Response:
        """Issue a GET using the capture client's retry and evidence policies."""
        return self.request(label, "GET", path, **kwargs)

    def write(self, name: str, data: object) -> None:
        """Replace a JSON output file with a complete UTF-8 representation."""
        self.out.mkdir(parents=True, exist_ok=True)
        path = self.out / name
        temporary = path.with_suffix(path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        temporary.replace(path)


def extension(r: requests.Response) -> str:
    """Select a file extension from the response media type."""
    kind = r.headers.get("Content-Type", "")
    for token, ext in (
        ("json", ".json"),
        ("xml", ".xml"),
        ("html", ".html"),
        ("text/plain", ".txt"),
    ):
        if token in kind:
            return ext
    return ".bin"


def publish(staging: Path, out: Path) -> None:
    """Publish a completed run and retain the previous output intact."""
    previous = None
    try:
        if out.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            previous = out.with_name(out.name + ".previous-" + stamp)
            rename_directory(out, previous)
        rename_directory(staging, out)
    except (OSError, KeyboardInterrupt) as error:
        if previous is not None and previous.exists():
            # An interrupt after installation leaves both complete captures in place.
            if isinstance(error, KeyboardInterrupt) and out.exists():
                raise
            try:
                if out.exists():
                    raise FileExistsError(out)
                rename_directory(previous, out)
            except OSError as restore_error:
                raise OSError(
                    f"Could not restore {out}. Previous capture retained at {previous}"
                ) from restore_error
        raise
