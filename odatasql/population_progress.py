"""Value-free population progress events and their CLI presentation."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TextIO


@dataclass(frozen=True)
class ProgressEvent:
    """A population milestone with request and work counters as of that event."""

    kind: str
    phase: str
    elapsed_seconds: float
    request_count: int
    set_name: str | None = None
    set_number: int | None = None
    set_count: int = 0
    page: int | None = None
    row_count: int | None = None
    navigation: str | None = None
    reason: str | None = None
    http_status: int | None = None
    wait_seconds: float | None = None
    set_order: tuple[str, ...] = ()
    relationship_order: tuple[str, ...] = ()
    minimum_pacing_seconds: float | None = None


type ProgressCallback = Callable[[ProgressEvent], None]


class ProgressCallbackError(RuntimeError):
    """A caller's progress callback raised an exception."""


class ProgressTracker:
    """Attach the active phase and set to events emitted by population operations."""

    def __init__(self, callback: ProgressCallback | None, start: float) -> None:
        self.callback = callback
        self.start = start
        self.phase = "prepare"
        self.requests = 0
        self.set_numbers: dict[str, int] = {}
        self.set_name: str | None = None
        self.navigation: str | None = None
        self.page: int | None = None

    def emit(self, kind: str, **details: Any) -> None:
        """Emit one event without exposing payloads, URLs or exception messages."""
        if self.callback is None:
            return
        name = details.get("set_name", self.set_name)
        context: dict[str, Any] = {
            "set_name": name,
            "set_number": self.set_numbers.get(name) if name is not None else None,
            "navigation": self.navigation,
            "page": self.page,
        }
        try:
            self.callback(
                ProgressEvent(
                    kind,
                    self.phase,
                    time.perf_counter() - self.start,
                    self.requests,
                    set_count=len(self.set_numbers),
                    **(context | details),
                )
            )
        except Exception as exc:
            raise ProgressCallbackError("Population progress callback failed.") from exc

    def begin_phase(self, phase: str) -> None:
        """Announce the start of a population phase."""
        self.phase = phase
        self.emit("phase_started")

    def plan(self, sets: tuple[str, ...], relationships: tuple[str, ...], delay: float) -> None:
        """Announce the work order and the lower bound from the configured pacing."""
        self.set_numbers = {name: number for number, name in enumerate(sets, start=1)}
        self.emit(
            "plan",
            set_order=sets,
            relationship_order=relationships,
            minimum_pacing_seconds=(len(sets) + len(relationships)) * delay,
        )

    @contextmanager
    def for_set(self, name: str, navigation: str | None = None) -> Iterator[None]:
        """Keep transport and page callbacks associated with the active work unit."""
        self.set_name, self.navigation, self.page = name, navigation, None
        try:
            self.emit("relationship_started" if navigation else "set_started")
            yield
        finally:
            self.set_name, self.navigation, self.page = None, None, None

    def page_read(self, number: int, rows: int, *, navigation: str | None = None) -> None:
        """Report one validated response page before consuming its records."""
        if navigation is None:
            self.page = number
            self.emit("page_read", row_count=rows)
        else:
            self.emit("page_read", page=number, row_count=rows, navigation=navigation)


class ConsoleProgress:
    """Render a live terminal status or periodic plain lines on redirected stderr."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.terminal = stream.isatty()
        self.width = 0
        self.last_line = -10.0
        self.plan_start = 0.0
        self.work = 0
        self.done = 0

    def finish(self) -> None:
        """Clear any live status before printing a permanent line or exiting."""
        if self.width:
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.width = 0

    def line(self, message: str) -> None:
        """Write a permanent line on stderr."""
        self.finish()
        print(message, file=self.stream, flush=True)

    def __call__(self, event: ProgressEvent) -> None:
        """Render progress and print retries and failed work as permanent lines."""
        if event.kind == "plan":
            self.plan_start = event.elapsed_seconds
            self.work = len(event.set_order) + len(event.relationship_order)
            if event.relationship_order:
                self.line("Relationship reads: " + ", ".join(event.relationship_order))
            self.line("Set order: " + ", ".join(event.set_order))
            minimum = event.minimum_pacing_seconds or 0
            self.line(
                f"At least {self.work} requests and {minimum:g}s of pacing. Estimate updates as work finishes."
            )
            return
        if event.kind in {
            "set_skipped",
            "set_failed",
            "relationship_failed",
            "retry_wait",
            "paging_fallback",
        }:
            name = event.set_name or event.phase
            status = f" (HTTP {event.http_status})" if event.http_status is not None else ""
            if event.kind == "retry_wait":
                self.line(f"{name}{status}: retrying after {event.wait_seconds or 0:g}s")
                return
            if event.kind == "paging_fallback":
                self.line(f"{name}{status}: retrying with offset paging")
                return
            self.line(f"{name}{status}: {event.reason}")
        if event.kind in {"set_loaded", "relationship_finished", "relationship_failed"} or (
            event.kind == "set_skipped" and event.phase == "load" and event.set_number is not None
        ):
            self.done += 1
        if self.terminal:
            self.status(event)
        elif event.kind in {"phase_started", "set_started", "relationship_started"} or (
            event.kind == "page_read" and event.elapsed_seconds - self.last_line >= 10
        ):
            self.last_line = event.elapsed_seconds
            self.line(self.format(event))

    def status(self, event: ProgressEvent) -> None:
        """Replace the previous terminal status on one line."""
        message = self.format(event)
        self.stream.write("\r" + message.ljust(self.width))
        self.stream.flush()
        self.width = len(message)

    def format(self, event: ProgressEvent) -> str:
        """Format only stable identifiers and progress counts."""
        name = f" {event.set_name}" if event.set_name else ""
        position = ""
        if event.set_number is not None:
            position = f" {event.set_number}/{event.set_count}"
        page = f" | page {event.page}" if event.page is not None else ""
        remaining = (
            f"~{(event.elapsed_seconds - self.plan_start) * max(self.work - self.done, 0) / self.done:.0f}s"
            if self.done and event.phase in {"relationships", "load"}
            else "--"
        )
        tail = (
            f"{position}{page} | {event.elapsed_seconds:.0f}s elapsed"
            f" | ETA {remaining} | {event.request_count} requests"
        )
        phase = event.phase.capitalize()
        if self.terminal and name:
            try:
                columns = os.get_terminal_size(self.stream.fileno()).columns
            except (OSError, ValueError):
                columns = 100
            available = max(columns - 1 - len(phase) - len(tail), 0)
            if len(name) > available:
                name = name[: available - 1] + "…" if available >= 3 else ""
        return phase + name + tail
