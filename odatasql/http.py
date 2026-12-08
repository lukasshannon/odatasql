"""Shared HTTP options and error handling for capture and population."""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests

HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
MAX_RETRY_WAIT = 60


@dataclass(frozen=True)
class RequestOptions:
    """Explicit credentials and HTTP environment settings for an OData service."""

    token: str = field(default="", repr=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    trust_env: bool = False

    def values(self) -> dict[str, str]:
        """Return validated request headers with a single source of authorization."""
        result: requests.structures.CaseInsensitiveDict[str] = (
            requests.structures.CaseInsensitiveDict()
        )
        for name, value in self.headers.items():
            if not HEADER_NAME.fullmatch(name) or name in result:
                raise ValueError("Expected unique HTTP header names.")
            if not value or re.search(r"[\x00-\x1f\x7f]", value) or value != value.strip():
                raise ValueError("Invalid HTTP header value.")
            if name.lower() in {"host", "content-length", "transfer-encoding", "connection"}:
                raise ValueError("Transport framing headers are managed by the HTTP client.")
            result[name] = value
        if self.token:
            if "Authorization" in result:
                raise ValueError("Supply authorization as a bearer token or a header.")
            if re.search(r"\s|[\x00-\x1f\x7f]", self.token):
                raise ValueError("Invalid bearer token.")
            result["Authorization"] = f"Bearer {self.token}"
        try:
            for value in result.values():
                value.encode("latin-1")
        except UnicodeEncodeError:
            raise ValueError("HTTP header values must be encodable as Latin-1.") from None
        return dict(result)

    def redact(self, message: str) -> str:
        """Scrub tokens and explicit header values from human-readable diagnostics."""
        for value in sorted({self.token, *self.headers.values()} - {""}, key=len, reverse=True):
            message = message.replace(value, "[redacted]")
        return message

    def configure(self, session: requests.Session) -> None:
        """Apply caller-provided headers and optionally enable the Requests environment."""
        headers = self.values()
        session.headers.update(headers)
        session.trust_env = self.trust_env
        if any(name.lower() == "authorization" for name in headers):
            session.auth = PreserveAuthorization()


class PreserveAuthorization(requests.auth.AuthBase):
    """Keep explicit authorization when opt-in environment settings include netrc."""

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        """Pass through the headers Requests already prepared."""
        return request


@contextmanager
def preserve_request_settings(session: requests.Session) -> Iterator[requests.Session]:
    """Restore the caller's headers and authentication settings after population."""
    headers, auth, trust_env = dict(session.headers), session.auth, session.trust_env
    try:
        yield session
    finally:
        session.headers.clear()
        session.headers.update(headers)
        session.auth = auth
        session.trust_env = trust_env


class RequestFailure(ValueError):
    """A sanitized population request failure with an optional status."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RequestBudgetExceeded(RequestFailure):
    """The population request budget is exhausted across all entity sets."""


def add_request_arguments(parser: argparse.ArgumentParser) -> None:
    """Expose the same credential and environment options on both commands."""
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--prompt-token", action="store_true", help="prompt for a bearer token")
    auth.add_argument(
        "--token-stdin", action="store_true", help="read the bearer token's first line"
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="NAME:VALUE",
        help="additional HTTP header (repeatable)",
    )
    parser.add_argument(
        "--header-stdin", action="store_true", help="read NAME:VALUE headers from stdin until EOF"
    )
    parser.add_argument(
        "--prompt-header",
        action="append",
        default=[],
        metavar="NAME",
        help="prompt for a header value without echoing it (repeatable)",
    )
    parser.add_argument(
        "--trust-env",
        action="store_true",
        help="use Requests environment proxy, CA bundle and netrc settings",
    )


def read_request_options(args: argparse.Namespace) -> RequestOptions:
    """Read credentials without repeating their values in errors."""
    token = ""
    if args.prompt_token or args.token_stdin:
        token = (
            getpass.getpass("Bearer token: ") if args.prompt_token else sys.stdin.readline()
        ).strip()
        if not token:
            raise ValueError("The bearer token was empty.")
    headers: requests.structures.CaseInsensitiveDict[str] = (
        requests.structures.CaseInsensitiveDict()
    )
    lines = list(args.header)
    if args.header_stdin:
        lines.extend(line.rstrip("\r\n") for line in sys.stdin if line.strip())
    for line in lines:
        name, separator, value = line.partition(":")
        name = name.strip()
        if not separator or not HEADER_NAME.fullmatch(name) or name in headers:
            raise ValueError("Expected unique NAME:VALUE headers.")
        headers[name] = value.strip()
    for name in args.prompt_header:
        if not HEADER_NAME.fullmatch(name) or name in headers:
            raise ValueError("Expected unique prompted HTTP header names.")
        headers[name] = getpass.getpass(f"{name}: ").strip()
    options = RequestOptions(token, dict(headers), args.trust_env)
    options.values()
    return options


def join_service_url(base: str, reference: str) -> str:
    """Resolve continuation URLs without dropping empty path segments."""
    ref = urlsplit(reference)
    if ref.scheme or ref.netloc or not ref.path or ref.path.startswith("/"):
        return urljoin(base, reference)
    source = urlsplit(base)
    if not source.path.startswith("/") and not source.netloc:
        return urljoin(base, reference)
    # urllib joins relative paths after dropping empty segments. Pass an
    # absolute path so it handles dot segments without collapsing slashes.
    parent = source.path.rpartition("/")[0]
    parts = parent.split("/") if parent else [""]
    for piece in ref.path.split("/"):
        if piece == "..":
            if len(parts) > 1:
                parts.pop()
        elif piece != ".":
            parts.append(piece)
    if ref.path.endswith(("/.", "/..")):
        parts.append("")
    path = "/".join(parts) or "/"
    return urlunsplit((source.scheme, source.netloc, path, ref.query, ref.fragment))
