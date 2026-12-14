"""Bounded service diagnostics and monotonic timing for population reports."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from urllib.parse import parse_qsl, quote, quote_plus, urlsplit

import requests

from odatasql.capture.json_input import decode_capture_json
from odatasql.http import RequestOptions

ERROR_BODY_LIMIT = 64 * 1024
LITERALS = re.compile(
    r"""(?<!\w)'(?:''|[^'])*'|"(?:\\.|[^"\\])*"|https?://\S+|"""
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b\d+\b",
    re.IGNORECASE,
)


def sanitized_service_error(
    response: requests.Response,
    url: str,
    session_headers: Mapping[str, str | bytes],
    options: RequestOptions,
) -> dict[str, str]:
    """Extract only the code and first message line from a small OData error response."""
    body = bytearray()
    try:
        for chunk in response.iter_content(chunk_size=4096):
            body.extend(chunk)
            if len(body) > ERROR_BODY_LIMIT:
                return {}
        payload = decode_capture_json(bytes(body), "Population service error")
    except (requests.RequestException, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    error = payload.get("error", payload.get("odata.error"))
    if not isinstance(error, dict):
        return {}
    message = error.get("message")
    if isinstance(message, dict):
        message = message.get("value")
    effective_headers = dict(session_headers)
    if response.request is not None:
        effective_headers.update(response.request.headers)
    headers = {
        name: value.decode("latin-1") if isinstance(value, bytes) else value
        for name, value in effective_headers.items()
    }
    secrets = {options.token, *options.headers.values(), *headers.values()}
    secrets.update(
        value.partition(" ")[2]
        for name, value in headers.items()
        if name.lower() in {"authorization", "proxy-authorization"}
    )
    secrets.update(
        part.partition("=")[2].strip()
        for name, value in headers.items()
        if name.lower() == "cookie"
        for part in value.split(";")
    )
    secrets.update(value for _, value in parse_qsl(urlsplit(url).query))
    variants = {
        variant
        for secret in secrets
        if secret
        for variant in (secret, quote(secret, safe=""), quote_plus(secret))
    }
    pattern = (
        re.compile("|".join(map(re.escape, sorted(variants, key=len, reverse=True))))
        if variants
        else None
    )

    def clean(value: str, limit: int, *, redact_literals: bool) -> str:
        lines = value.splitlines()
        line = lines[0] if lines else ""
        line = "".join(char for char in line if char.isprintable())
        if pattern:
            line = pattern.sub("[redacted]", line)
        if redact_literals:
            line = LITERALS.sub("[redacted]", line)
        return line.strip()[:limit]

    result = {}
    if isinstance(code := error.get("code"), str):
        result["code"] = clean(code, 120, redact_literals=False)
    if isinstance(message, str):
        result["message"] = clean(message, 240, redact_literals=True)
    return result


@dataclass
class Durations:
    """Track elapsed time and the portions spent pacing, backing off and requesting."""

    duration_seconds: float = 0.0
    pacing_seconds: float = 0.0
    retry_wait_seconds: float = 0.0
    response_seconds: float = 0.0


class PopulationMetrics:
    """Keep request measurements and optional HTTP diagnostics by source set."""

    def __init__(self, options: RequestOptions, report_service_errors: bool) -> None:
        self.options = options
        self.report_service_errors = report_service_errors
        self.service_errors: list[dict] = []
        self.signals: set[str] = set()
        self.observe_row: Callable[[str, dict], None] | None = None
        self.total = Durations()
        self.sets: dict[str, Durations] = {}
        self.current: tuple[str, str] | None = None

    @contextmanager
    def measure_set(self, name: str, phase: str) -> Iterator[None]:
        """Accumulate a set's work across expansion, load and probe phases."""
        previous = self.current
        self.current = (name, phase)
        duration = self.sets.setdefault(name, Durations())
        start = time.perf_counter()
        try:
            yield
        finally:
            duration.duration_seconds += time.perf_counter() - start
            self.current = previous

    def add(self, field: str, elapsed: float) -> None:
        """Record one interval globally and against the active set, when present."""
        setattr(self.total, field, getattr(self.total, field) + elapsed)
        if self.current is not None:
            timing = self.sets[self.current[0]]
            setattr(timing, field, getattr(timing, field) + elapsed)

    def record_error(
        self, response: requests.Response, url: str, session_headers: Mapping[str, str | bytes]
    ) -> None:
        """Retain optional diagnostics without storing request URLs or raw payloads."""
        if self.report_service_errors and response.status_code >= 400:
            detail = sanitized_service_error(response, url, session_headers, self.options)
            if detail:
                source = {}
                if self.current is not None:
                    source = {"set": self.current[0], "phase": self.current[1]}
                self.service_errors.append(
                    {"http_status": response.status_code, **source, **detail}
                )

    def report(self, start: float) -> dict:
        """Return the measured elapsed whole-run time and the per-set breakdown."""
        self.total.duration_seconds = time.perf_counter() - start
        result: dict = {
            "signals": sorted(self.signals),
            "timing": {
                **asdict(self.total),
                "sets": {name: asdict(duration) for name, duration in self.sets.items()},
            },
        }
        if self.report_service_errors:
            result["service_errors"] = self.service_errors
        return result
