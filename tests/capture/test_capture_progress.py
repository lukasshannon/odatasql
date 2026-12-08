"""Check durable survey progress through the public CLI using a synthetic transport."""

import json
from collections.abc import Iterable
from pathlib import Path

import pytest
import requests

from odatasql.capture.generic import capture_service, main, service_root
from odatasql.sqlite.recipe import compile_recipe

ROOT = "https://example.test/catalog"
METADATA = (
    (Path(__file__).resolve().parents[2] / "examples/catalog-v4/metadata.edmx")
    .read_bytes()
    .replace(
        b'<edmx:Reference Uri="https://metadata.invalid/core.xml">\n'
        b'    <edmx:Include Namespace="Org.OData.Core.V1" Alias="Core" />\n'
        b"  </edmx:Reference>\n",
        b"",
    )
    .replace(
        b'<e:NavigationProperty Name="Purchases"',
        b'<e:NavigationProperty Name="Peers" Type="Collection(E.Item)"/>'
        b'<e:NavigationProperty Name="Purchases"',
    )
)


@pytest.mark.parametrize(
    ("url", "mode", "delay", "budget", "message"),
    [
        (ROOT, "quick", 1, 10, "mode"),
        (ROOT, "check", float("nan"), 10, "delay"),
        (ROOT, "check", 1, 0, "budget"),
        ("https://example.test:bad/catalog", "check", 1, 10, "service root"),
        ("https://example.test:65536/catalog", "check", 1, 10, "service root"),
        ("https://[broken/catalog", "check", 1, 10, "service root"),
        (ROOT + "?", "check", 1, 10, "service root"),
        (ROOT + "#", "check", 1, 10, "service root"),
        (ROOT + "?extra=1", "check", 1, 10, "service root"),
    ],
)
def test_invalid_api_settings_leave_no_capture_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    mode: str,
    delay: float,
    budget: int,
    message: str,
) -> None:
    def unexpected_request(*args: object, **kwargs: object) -> None:
        pytest.fail("Capture contacted the service before validating settings")

    monkeypatch.setattr(requests.Session, "send", unexpected_request)
    monkeypatch.setattr("time.sleep", lambda _: None)
    with pytest.raises(ValueError, match=message):
        capture_service(url, tmp_path / "new" / "run", mode=mode, delay=delay, max_requests=budget)
    assert list(tmp_path.iterdir()) == []


def test_cli_reports_invalid_port_and_accepts_an_ipv6_metadata_url(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as error:
        main(["--service-url", "https://example.test:bad", "--out", str(tmp_path / "run")])
    assert error.value.code == 2
    assert "service root with a valid host and port" in capsys.readouterr().err
    assert service_root("http://[::1]:8080/odata/$metadata") == "http://[::1]:8080/odata"


def install_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, responses: Iterable[int | BaseException]
) -> list[dict]:
    replies = iter(responses)
    snapshots = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.url is not None
        if request.url.endswith("$metadata"):
            status, body = 200, METADATA
        else:
            (summary,) = tmp_path.glob("run.incomplete-*/summary.json")
            snapshot = json.loads(summary.read_bytes())
            assert snapshot["survey_status"] == "running"
            assert ROOT + snapshot["current_request"]["path"] == request.url
            snapshots.append(snapshot)
            reply = next(replies)
            if isinstance(reply, BaseException):
                raise reply
            status = reply
            body = b'{"value":[]}' if status == 200 else b"service error response"
        response = requests.Response()
        response.status_code = status
        response._content = body
        return response

    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(requests.Session, "send", send)
    return snapshots


@pytest.mark.parametrize(
    ("ending", "budget", "last_status", "error", "code"),
    [
        ([], 4, None, None, 1),
        ([429], 5, 429, None, 1),
        ([requests.Timeout("unpublished transport details")] * 3, 20, None, "Timeout", 1),
        ([KeyboardInterrupt()], 20, None, None, 130),
    ],
)
def test_interrupted_navigation_preserves_completed_results_and_pending_sets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ending: list[int | BaseException],
    budget: int,
    last_status: int | None,
    error: str | None,
    code: int,
) -> None:
    out = tmp_path / "run"
    out.mkdir()
    (out / "manifest.json").write_text('{"previous":true}')
    snapshots = install_transport(tmp_path, monkeypatch, [200, 200, 200, *ending])
    with pytest.raises(SystemExit) as exc:
        main(["--service-url", ROOT, "--out", str(out), "--max-requests", str(budget)])
    assert exc.value.code == code
    assert json.loads((out / "manifest.json").read_bytes()) == {"previous": True}
    (partial,) = tmp_path.glob("run.incomplete-*")
    summary = json.loads((partial / "summary.json").read_bytes())
    manifest = json.loads((partial / "manifest.json").read_bytes())
    assert summary["survey_status"] == manifest["run_status"] == "incomplete"
    assert summary["declared_sets"] == 2 and summary["service_document_status"] == 200
    first, second = summary["probes"]
    assert first["state"] == "interrupted" and first["status"] == 200
    assert first["planned_navigation"] == ["Peers", "Purchases"] and first["navigation"] == {
        "Peers": 200
    }
    assert second["state"] == "pending" and "status" not in second
    current = summary["current_request"]
    assert current["label"] == "Items.Purchases"
    attempts = manifest["requests"][current["manifest_offset"] :]
    assert len(attempts) == current["recorded_attempts"] == (0 if code == 130 else len(ending))
    assert current.get("last_status") == last_status and current.get("error") == error
    assert all(request["label"] == current["label"] for request in attempts)
    assert snapshots[2]["probes"][0]["navigation"] == {}
    assert (partial / "raw/metadata.xml").read_bytes() == METADATA
    assert b"unpublished" not in (partial / "summary.json").read_bytes()


@pytest.mark.parametrize(
    ("mode", "replies"), [("check", [404]), ("full", [200, 200, 404, 200, 403])]
)
def test_completed_survey_reports_http_outcomes_separately_from_interruptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, replies: list[int]
) -> None:
    snapshots = install_transport(tmp_path, monkeypatch, replies)
    out = tmp_path / "run"
    main(["--service-url", ROOT, "--out", str(out), "--mode", mode])
    summary = json.loads((out / "summary.json").read_bytes())
    assert summary["survey_status"] == "complete" and "current_request" not in summary
    assert summary["service_document_status"] == replies[0]
    assert len(snapshots) == len(replies)
    if mode == "full":
        items, purchases = summary["probes"]
        assert items["state"] == purchases["state"] == "http_error"
        assert items["navigation"] == {"Peers": 404, "Purchases": 200}
        assert purchases["status"] == 403 and "navigation" not in purchases
    else:
        assert summary["probes"] == []


@pytest.mark.parametrize("persistent", [False, True])
def test_failed_final_checkpoint_retains_readable_manifest_and_previous_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    persistent: bool,
) -> None:
    install_transport(tmp_path, monkeypatch, [200])
    out = tmp_path / "run"
    out.mkdir()
    (out / "manifest.json").write_bytes(b"previous")
    replace = Path.replace

    def fail_final_manifest(source: Path, destination: Path) -> Path:
        if destination.name == "manifest.json":
            status = json.loads(source.read_bytes())["run_status"]
            if status == "complete" or (persistent and status == "incomplete"):
                raise PermissionError("private filesystem detail")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", fail_final_manifest)
    with pytest.raises(SystemExit) as failure:
        main(["--service-url", ROOT, "--out", str(out), "--mode", "check"])
    assert failure.value.code == 1
    (partial,) = tmp_path.glob("run.incomplete-*")
    message = capsys.readouterr().err
    assert str(partial) in message and "private filesystem detail" not in message
    assert ("Could not mark the manifest incomplete" in message) == persistent
    assert (out / "manifest.json").read_bytes() == b"previous"
    manifest = json.loads((partial / "manifest.json").read_bytes())
    assert manifest["run_status"] == ("running" if persistent else "incomplete")


@pytest.mark.parametrize(
    ("budget", "response", "code", "reason"),
    [(1, [], 1, "budget"), (2, [KeyboardInterrupt()], 130, "Capture interrupted")],
)
def test_summary_write_failure_preserves_the_original_stop_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    budget: int,
    response: list[BaseException],
    code: int,
    reason: str,
) -> None:
    install_transport(tmp_path, monkeypatch, response)
    replace = Path.replace

    def lock_summary(source: Path, destination: Path) -> Path:
        if (
            destination.name == "summary.json"
            and json.loads(source.read_bytes())["survey_status"] == "incomplete"
        ):
            raise PermissionError("private filesystem detail")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", lock_summary)
    with pytest.raises(SystemExit) as failure:
        main(["--service-url", ROOT, "--out", str(tmp_path / "run"), "--max-requests", str(budget)])
    assert failure.value.code == code
    message = capsys.readouterr().err
    assert reason in message and "private filesystem detail" not in message
    (partial,) = tmp_path.glob("run.incomplete-*")
    manifest = json.loads((partial / "manifest.json").read_bytes())
    assert manifest["run_status"] == "incomplete"
    assert manifest["summary_write_error"] == "PermissionError"
    assert json.loads((partial / "summary.json").read_bytes())["survey_status"] == "running"


def test_failed_publication_reports_the_completed_capture_for_offline_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_transport(tmp_path, monkeypatch, [200])
    out = tmp_path / "run"
    out.mkdir()
    previous_manifest = out / "manifest.json"
    previous_manifest.write_bytes(b'{"run_status":"complete"}')
    rename = Path.rename

    def fail_install(source: Path, destination: Path) -> Path:
        if source.name.startswith("run.incomplete-") and destination == out:
            raise PermissionError("destination locked")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_install)
    with pytest.raises(SystemExit) as failure:
        main(["--service-url", ROOT, "--out", str(out), "--mode", "check"])
    assert failure.value.code == 1
    (staged,) = tmp_path.glob("run.incomplete-*")
    assert f"Completed capture: {staged}" in capsys.readouterr().err
    assert previous_manifest.read_bytes() == b'{"run_status":"complete"}'
    assert json.loads((staged / "manifest.json").read_bytes())["run_status"] == "complete"
    compile_recipe(staged, tmp_path / "recipe")
    assert (tmp_path / "recipe" / "schema.sql").is_file()


def test_service_document_saves_only_the_successful_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_transport(tmp_path, monkeypatch, [503, 200])
    out = tmp_path / "run"
    main(["--service-url", ROOT, "--out", str(out), "--mode", "check"])
    entries = json.loads((out / "manifest.json").read_bytes())["requests"]
    _, failed, recovered = entries
    assert failed["status"] == 503 and failed["file"] is None and failed["saved"] is None
    assert recovered["status"] == 200 and recovered["file"] == "raw/service.bin"
    assert (out / recovered["file"]).read_bytes() == b'{"value":[]}'


def test_service_document_write_failure_records_received_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from odatasql.capture.client import CaptureClient

    install_transport(tmp_path, monkeypatch, [200])

    def unavailable(
        self: CaptureClient, label: str, response: requests.Response, body: bytes
    ) -> None:
        raise OSError("private filesystem detail")

    monkeypatch.setattr(CaptureClient, "save", unavailable)
    with pytest.raises(SystemExit) as exc:
        main(["--service-url", ROOT, "--out", str(tmp_path / "run")])
    assert exc.value.code == 1
    (partial,) = tmp_path.glob("run.incomplete-*")
    manifest = json.loads((partial / "manifest.json").read_bytes())
    summary = json.loads((partial / "summary.json").read_bytes())
    assert manifest["run_status"] == summary["survey_status"] == "incomplete"
    assert manifest["requests"][-1]["file"] is None
    assert summary["current_request"]["last_status"] == 200
    assert summary["current_request"]["capture_error"] == "OSError"
    assert "private filesystem detail" not in capsys.readouterr().err


def test_budget_exhausted_before_service_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_transport(tmp_path, monkeypatch, [])
    with pytest.raises(SystemExit):
        main(["--service-url", ROOT, "--out", str(tmp_path / "run"), "--max-requests", "1"])
    (summary,) = tmp_path.glob("run.incomplete-*/summary.json")
    progress = json.loads(summary.read_bytes())
    assert progress["current_request"] == {
        "label": "service",
        "path": "/",
        "manifest_offset": 1,
        "recorded_attempts": 0,
    }
    assert progress["service_document_status"] is None
    assert [p["state"] for p in progress["probes"]] == ["pending", "pending"]
