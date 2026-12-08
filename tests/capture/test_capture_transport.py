"""Exercise the capture transport without a network connection or wall-clock waits."""

import hashlib
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Never, Self
from unittest.mock import Mock

import pytest
import requests

from odatasql.capture import client as transport

type ClientFixture = tuple[transport.CaptureClient, list[float]]
type Reply = tuple[int, dict[str, str], bytes] | Exception


@pytest.fixture
def client_and_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ClientFixture]:
    client = transport.CaptureClient("https://catalog.example", tmp_path, 1, 10)
    client.session.trust_env = False
    waits: list[float] = []
    monkeypatch.setattr(transport.time, "sleep", waits.append)
    yield client, waits
    client.session.close()


def replies(
    monkeypatch: pytest.MonkeyPatch, client: transport.CaptureClient, *sequence: Reply
) -> list[requests.PreparedRequest]:
    pending = iter(sequence)
    calls = []

    def send(
        request: requests.PreparedRequest, *, timeout: float, allow_redirects: bool
    ) -> requests.Response:
        assert allow_redirects is False
        calls.append(request)
        reply = next(pending)
        if isinstance(reply, Exception):
            raise reply
        status, headers, content = reply
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = content
        return response

    monkeypatch.setattr(client.session, "send", send)
    return calls


def test_retry_after_then_recover_and_redact_manifest(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, waits = client_and_waits
    client.session.headers.update({"Authorization": "Bearer test-secret", "X-Api-Key": "test-key"})
    calls = replies(
        monkeypatch,
        client,
        (429, {"Retry-After": "30"}, b"busy"),
        (200, {"Set-Cookie": "test-cookie", "Content-Type": "application/xml"}, b"<root/>"),
    )
    response = client.get("metadata", "/$metadata")
    assert response.status_code == 200
    assert waits == [1, 30]
    assert len(calls) == 2
    persisted = (client.out / "manifest.json").read_text()
    for secret in ("test-secret", "test-key", "test-cookie"):
        assert secret not in persisted
    first, last = json.loads(persisted)["requests"]
    assert [first["wait_seconds"], last["wait_seconds"]] == waits
    assert (first["attempt"], first["status"], last["attempt"], last["status"]) == (1, 429, 2, 200)
    assert (client.out / last["file"]).read_bytes() == b"<root/>"
    assert last["saved_sha256"] == hashlib.sha256(b"<root/>").hexdigest()


def test_cooldown_carries_to_next_route_and_clears_after_success(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service failure on one route can delay a different route's first attempt."""
    client, waits = client_and_waits
    replies(
        monkeypatch,
        client,
        (500, {"Retry-After": "35"}, b"busy"),
        (200, {}, b"ok"),
        (200, {}, b"ok"),
    )
    assert client.get("items", "/Items?$top=0").status_code == 500
    assert client.get("orders", "/Orders?$top=0").status_code == 200
    assert client.get("stores", "/Stores?$top=0").status_code == 200
    entries = json.loads((client.out / "manifest.json").read_bytes())["requests"]
    assert [entry["wait_seconds"] for entry in entries] == waits == [1, 35, 1]
    assert [entry["attempt"] for entry in entries] == [1, 1, 1]


@pytest.mark.parametrize(
    "timestamp",
    [
        "Sun, 06 Nov 1994 08:49:37 GMT",
        "Sunday, 06-Nov-94 08:49:37 GMT",
        "Sun Nov  6 08:49:37 1994",
    ],
)
def test_retry_after_uses_utc_for_http_dates(
    timestamp: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Mock()
    clock.now.return_value = datetime(1994, 11, 6, 8, 49, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(transport, "datetime", clock)
    assert transport.retry_after(timestamp) == 30


@pytest.mark.parametrize("delay", ["9" * 40, "9" * 400])
def test_unrepresentable_retry_delay_stops_before_another_request(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch, delay: str
) -> None:
    client, _ = client_and_waits
    calls = replies(monkeypatch, client, (429, {"Retry-After": delay}, b"busy"))

    def sleep(seconds: float) -> None:
        if seconds >= 1e30:
            raise OverflowError("platform sleep overflow")

    monkeypatch.setattr(transport.time, "sleep", sleep)
    with pytest.raises(transport.StopBackup, match="delay"):
        client.get("metadata", "/$metadata")
    assert len(calls) == 1
    assert json.loads((client.out / "manifest.json").read_bytes())["requests"][0]["status"] == 429


@pytest.mark.parametrize("value", ["+30", "30.5", "3e2", "3_0"])
def test_invalid_retry_after_numeric_forms_use_normal_backoff(value: str) -> None:
    assert transport.retry_after(value) == 0


def test_request_budget_counts_retries(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, waits = client_and_waits
    client.max_requests = 2
    replies(monkeypatch, client, requests.Timeout("private detail"), (503, {}, b""))
    with pytest.raises(transport.StopBackup, match="budget"):
        client.get("metadata", "/$metadata")
    assert waits == [1, 10]
    entries = json.loads((client.out / "manifest.json").read_text())["requests"]
    assert [entry["wait_seconds"] for entry in entries] == waits
    assert entries[0]["error"] == "Timeout"
    assert entries[1]["status"] == 503
    assert "private detail" not in str(entries)


def test_repeated_connection_failures_stop_after_backoff(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, waits = client_and_waits
    replies(monkeypatch, client, *(requests.ConnectionError() for _ in range(3)))
    with pytest.raises(transport.StopBackup, match="Three consecutive"):
        client.get("service", "/")
    assert waits == [1, 10, 20]
    assert [entry["attempt"] for entry in client.manifest] == [1, 2, 3]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/"),
        ("GET", "//elsewhere.example"),
        ("GET", "/Items#fragment"),
        ("GET", "/Items"),
        ("GET", "/Items?$top=2"),
        ("GET", "/Items?$top=1"),
        ("GET", "/Items?$top=1&$expand=Tags"),
    ],
)
def test_out_of_scope_request_is_recorded_before_transport(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch, method: str, path: str
) -> None:
    client, waits = client_and_waits
    calls = replies(monkeypatch, client)
    with pytest.raises(ValueError):
        client.request("probe", method, path)
    assert not calls and not waits
    (entry,) = json.loads((client.out / "manifest.json").read_text())["requests"]
    assert entry["status"] is None and entry["refused"]


def test_duplicate_responses_share_a_file_and_unsaved_probes_leave_no_body(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = client_and_waits
    ok = (200, {"Content-Type": "application/json"}, b'{"value":[]}')
    replies(monkeypatch, client, ok, ok, (200, {}, b"row-content"))
    client.get("first", "/")
    client.get("again", "/")
    client.get("probe", "/Items?$top=0", save=False)
    first, again, probe = client.manifest
    assert first["file"] == again["file"]
    assert probe["file"] is None and probe["saved_bytes"] == 0
    assert len(list((client.out / "raw").iterdir())) == 1


@pytest.mark.parametrize(
    ("first_label", "second_label"),
    [
        ("page", "page"),
        ("items/current page", "items/current+page"),
    ],
)
def test_label_collisions_preserve_every_manifest_body(
    client_and_waits: ClientFixture,
    monkeypatch: pytest.MonkeyPatch,
    first_label: str,
    second_label: str,
) -> None:
    client, _ = client_and_waits
    headers = {"Content-Type": "application/json"}
    replies(
        monkeypatch,
        client,
        *((200, headers, b) for b in (b"first", b"second", b"third", b"first", b"second")),
    )
    for label in (first_label, second_label, first_label, "other", second_label):
        client.get(label, "/")
    manifest = json.loads((client.out / "manifest.json").read_bytes())["requests"]
    files = [r["file"] for r in manifest]
    assert files[0] == files[3] and files[1] == files[4]
    assert len(set(files)) == 3
    for record, expected in zip(
        manifest, (b"first", b"second", b"third", b"first", b"second"), strict=True
    ):
        body = (client.out / record["file"]).read_bytes()
        assert body == expected
        assert len(body) == record["saved_bytes"]
        assert hashlib.sha256(body).hexdigest() == record["saved_sha256"]


def test_retry_and_existing_files_keep_their_original_bytes(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = client_and_waits
    raw = client.out / "raw"
    raw.mkdir()
    (raw / "service.json").write_bytes(b"earlier snapshot")
    headers = {"Content-Type": "application/json"}
    replies(
        monkeypatch,
        client,
        (503, headers, b"busy"),
        (200, headers, b"recovered"),
        (200, headers, b"next body"),
    )
    client.get("service", "/")
    client.get("service.attempt-2", "/")
    assert (raw / "service.json").read_bytes() == b"earlier snapshot"
    assert [(client.out / entry["file"]).read_bytes() for entry in client.manifest] == [
        b"busy",
        b"recovered",
        b"next body",
    ]


def test_fallback_collision_and_nested_directory_collision(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = client_and_waits
    raw = client.out / "raw"
    raw.mkdir()
    (raw / "name.bin").write_bytes(b"keep")
    fallback = raw / (hashlib.sha256(b"new").hexdigest() + ".bin")
    fallback.write_bytes(b"also keep")
    replies(monkeypatch, client, (200, {}, b"new"), (200, {}, b"nested"))
    client.get("name", "/")
    client.get("name.bin/nested", "/")
    first, second = client.manifest
    assert (client.out / first["file"]).read_bytes() == b"new"
    assert (client.out / second["file"]).read_bytes() == b"nested"
    assert fallback.read_bytes() == b"also keep" and (raw / "name.bin").read_bytes() == b"keep"


def test_reduced_responses_preserve_distinct_wire_and_file_hashes(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = client_and_waits
    replies(monkeypatch, client, (200, {}, b"first raw"), (200, {}, b"second raw"), (200, {}, b""))
    for shape in (b"first shape", b"second shape"):
        client.get("sample", "/Items?$top=1", save=lambda response: shape)
    client.get("empty", "/")
    for entry, raw, reduced in zip(
        client.manifest[:2],
        (b"first raw", b"second raw"),
        (b"first shape", b"second shape"),
        strict=True,
    ):
        assert entry["sha256"] == hashlib.sha256(raw).hexdigest()
        assert entry["saved_sha256"] == hashlib.sha256(reduced).hexdigest()
        assert (
            entry["saved"] == "structure" and (client.out / entry["file"]).read_bytes() == reduced
        )
    assert client.manifest[-1]["saved"] is None and client.manifest[-1]["file"] is None


@pytest.mark.parametrize("fail_at", ["callback", "write"])
def test_failed_body_processing_keeps_http_evidence_and_allows_a_later_save(
    client_and_waits: ClientFixture, monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    client, _ = client_and_waits
    payload = b"original response"
    reduced = b"reduced body"
    replies(monkeypatch, client, (200, {}, payload), (200, {}, payload))
    with monkeypatch.context() as patch:

        def reduce_body(response: requests.Response) -> bytes:
            if fail_at == "callback":
                raise ValueError("private callback detail")
            return reduced

        if fail_at == "write":
            open_path = Path.open

            class PartialWrite:
                def __init__(self, stream: IO[bytes]) -> None:
                    self.stream = stream

                def __enter__(self) -> Self:
                    return self

                def __exit__(self, *exc: object) -> None:
                    self.stream.close()

                def write(self, data: bytes) -> Never:
                    self.stream.write(data[:2])
                    raise OSError("private disk detail")

            def open_file(
                path: Path, mode: str = "r", *args: Any, **kwargs: Any
            ) -> IO | PartialWrite:
                stream = open_path(path, mode, *args, **kwargs)
                return PartialWrite(stream) if mode == "xb" else stream

            patch.setattr(Path, "open", open_file)
        with pytest.raises(ValueError if fail_at == "callback" else OSError):
            client.get("sample", "/Items?$top=1", save=reduce_body)
    checkpoint = (client.out / "manifest.json").read_bytes()
    assert b"private" not in checkpoint
    (entry,) = json.loads(checkpoint)["requests"]
    assert entry["status"] == 200 and entry["sha256"] == hashlib.sha256(payload).hexdigest()
    assert entry["capture_error"] == ("ValueError" if fail_at == "callback" else "OSError")
    assert entry["file"] is None and entry["saved_sha256"] is None and entry["saved_bytes"] == 0
    assert not list((client.out / "raw").glob("*"))
    client.get("sample", "/Items?$top=1", save=lambda response: reduced)
    assert client.manifest[-1]["file"] == "raw/sample.bin"
    assert (client.out / "raw/sample.bin").read_bytes() == reduced
