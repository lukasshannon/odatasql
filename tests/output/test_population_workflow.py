"""Verify population and capture controls without network access or real credentials."""

import io
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
import requests

from odatasql.capture.generic import capture_service
from odatasql.cli import main
from odatasql.diff import compare
from odatasql.http import RequestBudgetExceeded, RequestFailure, RequestOptions
from odatasql.populate import ProgressEvent, populate, probe_sets
from odatasql.population_progress import ProgressCallbackError
from odatasql.sqlite.population_output import repair_references
from odatasql.sqlite.population_resume import population_lease, resume_path
from odatasql.sqlite.recipe import compile_recipe

ROOT = "https://catalog.example//odata"
TOKEN = "fixture-bearer-value"
TENANT = "fixture-tenant-value"
METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
<EntityType Name="Parent"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
<EntityType Name="Child"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="ParentId" Type="Edm.Int32"/>
<NavigationProperty Name="Parent" Type="Demo.Parent">
<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/></NavigationProperty></EntityType>
<EntityContainer Name="Api"><EntitySet Name="Parents" EntityType="Demo.Parent"/>
<EntitySet Name="Children" EntityType="Demo.Child"/></EntityContainer>
</Schema></DataServices></Edmx>"""
type Reply = tuple[int, dict, dict[str, str]]


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Callable:
    """Install a path-aware fake service and collect requests and pacing delays."""

    def install(metadata: str, pages: dict[str, list[Reply]]) -> tuple[list[str], list[float]]:
        calls: list[str] = []
        waits: list[float] = []

        def send(
            session: requests.Session, request: requests.PreparedRequest, **kw: object
        ) -> requests.Response:
            assert kw["allow_redirects"] is False
            assert request.url is not None
            assert request.url.startswith(ROOT + "/")
            assert request.headers["Authorization"] == "Bearer " + TOKEN
            assert request.headers["X-Tenant"] == TENANT
            route = request.url.removeprefix(ROOT)
            calls.append(route)
            response = requests.Response()
            setattr(response, "_content_consumed", True)
            response.headers["X-Echo"] = TOKEN
            response.headers["X-Tenant"] = TENANT
            if route == "/$metadata":
                assert request.headers["Accept"] == "application/xml"
                response.status_code = 200
                response._content = metadata.encode()
            elif route == "/":
                response.status_code = 200
                response._content = b'{"value":[{"name":"Parents"},{"name":"Children"}]}'
            else:
                status, body, headers = pages[route].pop(0)
                response.status_code = status
                response._content = json.dumps(body).encode()
                response.headers.update(headers)
            return response

        monkeypatch.setattr(requests.Session, "send", send)
        monkeypatch.setattr("time.sleep", waits.append)
        return calls, waits

    return install


def options() -> RequestOptions:
    return RequestOptions(TOKEN, {"X-Tenant": TENANT})


def ok(*rows: dict, link: str | None = None) -> Reply:
    payload: dict = {"value": list(rows)}
    if link is not None:
        payload["@odata.nextLink"] = link
    return 200, payload, {}


def snapshot(tmp_path: Path) -> Path:
    return capture_service(
        ROOT, tmp_path / "capture", mode="check", delay=1, max_requests=2, request_options=options()
    )


def offset_route(name: str, size: int, offset: int, key: str = "Id") -> str:
    """Build the expected wire route for an ordered offset page."""
    return f"/{name}?%24top={size}&%24skip={offset}&%24orderby={key}"


def test_offset_paging_and_repeatable_cli_overrides(
    wire: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = {
        offset_route("Parents", 2, 0): [ok({"Id": 1}, {"Id": 2})],
        offset_route("Parents", 2, 2): [ok({"Id": 3})],
        offset_route("Children", 1, 0): [ok({"Id": 4, "ParentId": 3})],
        offset_route("Children", 1, 1): [ok()],
    }
    calls, _ = wire(METADATA, routes)
    capture = snapshot(tmp_path)
    database = tmp_path / "rows.sqlite"
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            str(capture),
            "--out",
            str(database),
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
            "--page-size",
            "2",
            "--page-size-for",
            "Child=5",
            "--page-size-for",
            "^Children$=1",
        ]
    )
    assert calls[2:] == list(routes)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT Id FROM Parent ORDER BY Id").fetchall() == [(1,), (2,), (3,)]
        assert db.execute("SELECT Id, ParentId FROM Child").fetchall() == [(4, 3)]


@pytest.mark.parametrize("budget", [None, 1])
def test_initial_http_500_retries_paged_and_shares_the_request_budget(
    wire: Callable, tmp_path: Path, budget: int | None
) -> None:
    routes = {
        "/Parents": [(500, {"message": TOKEN}, {})],
        offset_route("Parents", 100, 0): [ok({"Id": 1}, link="?cursor=2")],
        "/Parents?cursor=2": [ok({"Id": 2})],
        "/Children": [ok({"Id": 3, "ParentId": 2})],
    }
    calls, _ = wire(METADATA, routes)
    capture = snapshot(tmp_path)
    database = tmp_path / "rows.sqlite"
    if budget:
        with pytest.raises(RequestBudgetExceeded):
            populate(
                capture,
                database,
                request_options=options(),
                max_requests=budget,
                on_server_error="retry-paged",
            )
        assert calls[2:] == ["/Parents"]
        assert not database.exists()
    else:
        assert (
            populate(capture, database, request_options=options(), on_server_error="retry-paged")
            == 3
        )
        assert calls[2:] == list(routes)
        report = json.loads(database.with_suffix(".sqlite.report.json").read_bytes())
        assert report["paging_fallback_sets"] == ["Parents"]
        assert report["request_count"] == 4
        assert TOKEN not in json.dumps(report)


def test_repeated_offset_page_rolls_back_the_set(wire: Callable, tmp_path: Path) -> None:
    calls, _ = wire(
        METADATA,
        {
            offset_route("Parents", 2, 0): [ok({"Id": 1}, {"Id": 2})],
            offset_route("Parents", 2, 2): [ok({"Id": 2}, {"Id": 1})],
            "/Children": [ok({"Id": 3, "ParentId": None})],
        },
    )
    database = tmp_path / "rows.sqlite"
    assert (
        populate(
            snapshot(tmp_path),
            database,
            request_options=options(),
            page_size_for=("Parents=2",),
            on_error="skip",
        )
        == 1
    )
    assert calls[-1] == "/Children"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT Id FROM Parent").fetchall() == []


def test_later_server_page_500_does_not_restart_the_set(wire: Callable, tmp_path: Path) -> None:
    calls, _ = wire(
        METADATA,
        {
            "/Parents": [ok({"Id": 1}, link="?cursor=2")],
            "/Parents?cursor=2": [(500, {}, {})],
        },
    )
    with pytest.raises(RequestFailure, match="500"):
        populate(
            snapshot(tmp_path),
            tmp_path / "rows.sqlite",
            request_options=options(),
            on_server_error="retry-paged",
        )
    assert calls[2:] == ["/Parents", "/Parents?cursor=2"]


def test_composite_key_paging_hands_off_to_a_server_continuation(
    wire: Callable, tmp_path: Path
) -> None:
    metadata = METADATA.replace(
        '<EntityType Name="Child"><Key><PropertyRef Name="Id"/></Key>',
        '<EntityType Name="Child"><Key><PropertyRef Name="Id"/>'
        '<PropertyRef Name="Group"/></Key>'
        '<Property Name="Group" Type="Edm.Int32" Nullable="false"/>',
    )
    routes = {
        offset_route("Children", 1, 0, "Id%2CGroup"): [ok({"Id": 1, "Group": 1, "ParentId": None})],
        offset_route("Children", 1, 1, "Id%2CGroup"): [
            ok({"Id": 1, "Group": 2, "ParentId": None}, link="?cursor=remaining")
        ],
        "/Children?cursor=remaining": [ok({"Id": 2, "Group": 1, "ParentId": None})],
    }
    calls, _ = wire(metadata, routes)
    assert (
        populate(
            snapshot(tmp_path),
            tmp_path / "rows.sqlite",
            request_options=options(),
            page_size=1,
            include=("Children",),
        )
        == 3
    )
    assert calls[2:] == list(routes)


def test_failed_paged_fallback_is_reported_before_skipping_set(
    wire: Callable, tmp_path: Path
) -> None:
    calls, _ = wire(
        METADATA,
        {
            "/Parents": [(500, {}, {})],
            offset_route("Parents", 100, 0): [(500, {}, {})],
            "/Children": [ok({"Id": 1, "ParentId": None})],
        },
    )
    database = tmp_path / "rows.sqlite"
    assert (
        populate(
            snapshot(tmp_path),
            database,
            request_options=options(),
            on_error="skip",
            on_server_error="retry-paged",
        )
        == 1
    )
    report = json.loads(database.with_suffix(".sqlite.report.json").read_bytes())
    assert report["paging_fallback_sets"] == ["Parents"]
    assert report["skipped_sets"][0]["http_status"] == 500
    assert calls[2:] == ["/Parents", offset_route("Parents", 100, 0), "/Children"]


@pytest.mark.parametrize(
    ("status", "budget", "stopped"),
    [(403, 4, None), (401, 4, "token_expired_or_refused"), (200, 1, "request_budget_exhausted")],
)
def test_probe_reports_status_and_pending_sets_without_writing_a_database(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    budget: int,
    stopped: str | None,
) -> None:
    secret_filter = "Id gt 7"
    query_file = tmp_path / "queries.json"
    query_file.write_text(json.dumps({"Parents": {"$filter": secret_filter}}), encoding="utf-8")
    routes = {
        "/Parents?%24filter=Id+gt+7&%24top=1": [(status, {"message": TOKEN}, {})],
        "/Children?%24top=1": [ok({"Id": 3, "ParentId": None}, link="?never-read")],
    }
    calls, waits = wire(METADATA, routes)
    capture = snapshot(tmp_path)
    report_path = tmp_path / "probe.json"
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    command = [
        "populate",
        str(capture),
        "--probe",
        "--out",
        str(report_path),
        "--token-stdin",
        "--header",
        f"X-Tenant:{TENANT}",
        "--query-options",
        str(query_file),
        "--delay",
        "2",
        "--max-requests",
        str(budget),
    ]
    if stopped:
        with pytest.raises(SystemExit) as error:
            main(command)
        assert error.value.code == 1
    else:
        main(command)
    report = json.loads(report_path.read_bytes())
    assert json.loads(capsys.readouterr().out) == report
    assert report["stop_reason"] == stopped
    assert report["probes"][0]["http_status"] == status
    assert (
        report["probes"][1]["state"]
        == {
            None: "checked",
            "token_expired_or_refused": "pending",
            "request_budget_exhausted": "interrupted",
        }[stopped]
    )
    assert report["request_count"] == (1 if stopped else 2)
    assert calls[2:] == list(routes)[: report["request_count"]]
    assert waits[2:] == [2] * report["request_count"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture", "probe.json", "queries.json"]
    assert all(value not in json.dumps(report) for value in (secret_filter, TOKEN, TENANT))


def test_probe_with_local_metadata_and_selection_prints_only_report(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls, _ = wire(METADATA, {"/Children?%24top=1": [(500, {}, {})]})
    metadata = tmp_path / "model.xml"
    metadata.write_text(METADATA, encoding="utf-8")
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            "--probe",
            "--metadata",
            str(metadata),
            "--service-url",
            ROOT,
            "--exclude",
            "Parents",
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert report["skipped_sets"] == [{"name": "Parents", "reason": "excluded"}]
    assert report["probes"][0]["http_status"] == 500
    assert calls == ["/Children?%24top=1"]
    assert list(tmp_path.iterdir()) == [metadata]


def test_set_query_options_survive_offset_paging_and_server_continuations(
    wire: Callable, tmp_path: Path
) -> None:
    secret = "ParentId gt 1"
    routes = {
        "/Parents": [ok({"Id": 3}, {"Id": 4})],
        "/Children?%24filter=ParentId+gt+1&%24select=Id%2CParentId&%24orderby=ParentId+desc%2CId&%24top=1&%24skip=0": [
            ok({"Id": 9, "ParentId": 4})
        ],
        "/Children?%24filter=ParentId+gt+1&%24select=Id%2CParentId&%24orderby=ParentId+desc%2CId&%24top=1&%24skip=1": [
            ok({"Id": 8, "ParentId": 3}, link="?cursor=last")
        ],
        "/Children?cursor=last": [ok()],
    }
    calls, _ = wire(METADATA, routes)
    db = tmp_path / "rows.sqlite"
    assert (
        populate(
            snapshot(tmp_path),
            db,
            request_options=options(),
            query_options={
                "Children": {
                    "$filter": secret,
                    "$select": "Id,ParentId",
                    "$orderby": "ParentId desc",
                }
            },
            page_size_for=("Children=1",),
        )
        == 4
    )
    assert calls[2:] == list(routes)
    assert secret not in db.with_suffix(".sqlite.report.json").read_text()
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT Id,ParentId FROM Child ORDER BY Id").fetchall() == [
            (8, 3),
            (9, 4),
        ]


@pytest.mark.parametrize(
    "option",
    [
        {"$expand": "Parent"},
        {"$apply": "groupby((ParentId))"},
        {"$select": "Parent($expand=Children)"},
        {"$top": "100"},
    ],
)
def test_query_options_reject_loader_owned_or_shape_changing_queries(
    wire: Callable, tmp_path: Path, option: dict[str, str]
) -> None:
    calls, _ = wire(METADATA, {})
    capture = snapshot(tmp_path)
    with pytest.raises(ValueError, match="supported|nested"):
        populate(
            capture,
            tmp_path / "rows.sqlite",
            request_options=options(),
            query_options={"Children": option},
        )
    assert calls == ["/$metadata", "/"]


def test_query_file_preserves_filters_for_inferred_relationships(
    wire: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = METADATA.replace('<Property Name="ParentId" Type="Edm.Int32"/>', "").replace(
        '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>', ""
    )
    filter_option = "%24filter=Id+gt+2"
    routes = {
        f"/Children?%24expand=Parent&{filter_option}": [ok({"Id": 3, "Parent": {"Id": 5}})],
        "/Parents": [ok({"Id": 5})],
        f"/Children?{filter_option}": [(500, {}, {})],
        f"/Children?{filter_option}&%24top=100&%24skip=0&%24orderby=Id": [ok({"Id": 3})],
    }
    calls, _ = wire(metadata, routes)
    query_file = tmp_path / "queries.json"
    query_file.write_text('{"Children":{"$filter":"Id gt 2"}}', encoding="utf-8")
    database = tmp_path / "rows.sqlite"
    capture = snapshot(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            str(capture),
            "--out",
            str(database),
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
            "--query-options",
            str(query_file),
            "--on-server-error",
            "retry-paged",
        ]
    )
    assert calls[2:] == list(routes)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM Child").fetchall() == [(3, 5)]


def test_probe_retry_counts_toward_the_request_budget(wire: Callable, tmp_path: Path) -> None:
    calls, waits = wire(
        METADATA, {"/Parents?%24top=1": [(429, {}, {"Retry-After": "3"}), ok({"Id": 1})]}
    )
    report = probe_sets(
        snapshot(tmp_path),
        request_options=options(),
        include=("Parents",),
        delay=1,
        max_requests=2,
    )
    assert report["stop_reason"] is None
    assert report["request_count"] == report["probes"][0]["request_count"] == 2
    assert report["probes"][0]["http_status"] == 200
    assert calls[2:] == ["/Parents?%24top=1"] * 2 and waits[2:] == [1, 3]


def test_skip_row_reports_constraint_columns_and_positions_without_values(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    metadata = METADATA.replace(
        '<Property Name="ParentId" Type="Edm.Int32"/>',
        '<Property Name="ParentId" Type="Edm.Int32"/>'
        '<Property Name="Label" Type="Edm.String" Nullable="false" MaxLength="5"/>'
        '<Property Name="Ascii" Type="Edm.String" Unicode="false"/>',
    )
    routes = {
        "/Parents": [ok({"Id": 981100})],
        "/Children": [
            ok(
                {"Id": 981101, "ParentId": 981100, "Label": "good", "Ascii": None},
                {"Id": 981101, "ParentId": 981100, "Label": "dupe", "Ascii": None},
                {"Id": 981102, "ParentId": None, "Label": None, "Ascii": None},
                link="?page=2",
            )
        ],
        "/Children?page=2": [
            ok(
                {"Id": 981103, "ParentId": None, "Label": "do-not-repeat-length", "Ascii": None},
                {"Id": 981104, "ParentId": None, "Label": "bad", "Ascii": "privaté-check"},
                {"Id": 981105, "ParentId": 981199, "Label": "lost", "Ascii": None},
                {"Id": 981106, "ParentId": 981100, "Label": "keep", "Ascii": "ok"},
            )
        ],
    }
    wire(metadata, routes)
    database = tmp_path / "rows.sqlite"
    capture = snapshot(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            str(capture),
            "--out",
            str(database),
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
            "--on-row-error",
            "skip-row",
        ]
    )
    body = database.with_suffix(".sqlite.report.json").read_text(encoding="utf-8")
    report = json.loads(body)
    assert report["skipped_rows_by_constraint"] == {
        "unique": 1,
        "not_null": 1,
        "length": 1,
        "check": 1,
        "foreign_key": 1,
    }
    assert [
        (r["table"], r["page"], r["row"], r["constraint"], r["columns"])
        for r in report["row_errors"]
    ] == [
        ("Child", 1, 2, "unique", ["Id"]),
        ("Child", 1, 3, "not_null", ["Label"]),
        ("Child", 2, 1, "length", ["Label"]),
        ("Child", 2, 2, "check", ["Ascii"]),
        ("Child", 2, 3, "foreign_key", ["ParentId"]),
    ]
    captured = capsys.readouterr()
    public = body + captured.out + captured.err + caplog.text
    for secret in (
        TOKEN,
        TENANT,
        "98110",
        "981199",
        "do-not-repeat-length",
        "privaté-check",
        "dupe",
    ):
        assert secret not in public
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT Id FROM Child ORDER BY Id").fetchall() == [(981101,), (981106,)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("kind", ["not_null", "foreign_key"])
def test_aborted_constraint_writes_separate_report(
    wire: Callable, tmp_path: Path, kind: str
) -> None:
    offending = (
        {"Id": None, "ParentId": None}
        if kind == "not_null"
        else {
            "Id": 981210,
            "ParentId": 981211,
        }
    )
    wire(METADATA, {"/Parents": [ok({"Id": 981200})], "/Children": [ok(offending)]})
    db = tmp_path / "existing.db"
    report = db.with_suffix(".db.report.json")
    db.write_bytes(b"previous snapshot")
    report.write_bytes(b"previous report")
    with pytest.raises(ValueError, match="page 1, row 1") as error:
        populate(snapshot(tmp_path), db, request_options=options(), replace=True)
    assert db.read_bytes() == b"previous snapshot" and report.read_bytes() == b"previous report"
    failed = db.with_suffix(".db.failed.report.json").read_text(encoding="utf-8")
    assert "98121" not in failed + str(error.value)
    data = json.loads(failed)
    assert data["status"] == "failed"
    assert data["row_errors"][0]["constraint"] == kind


def test_cli_groups_skipped_sets_by_cause_and_http_status(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    names = ("Closed", "Denied", "Gone", "Fault", "Malformed", "Duplicate")
    metadata = METADATA.replace(
        "</EntityContainer>",
        "".join(f'<EntitySet Name="{name}" EntityType="Demo.{name}"/>' for name in names)
        + "</EntityContainer>",
    ).replace(
        "<EntityContainer",
        "".join(
            f'<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>'
            '<Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>'
            for name in names
        )
        + "<EntityContainer",
    )
    wire(
        metadata,
        {
            "/Parents": [ok({"Id": 1})],
            "/Children": [ok({"Id": 2, "ParentId": 1})],
            "/Denied": [(403, {}, {})],
            "/Gone": [(404, {}, {})],
            "/Fault": [(500, {}, {})],
            "/Malformed": [(200, {"value": ["private-payload"]}, {})],
            "/Duplicate": [ok({"Id": 981301}, {"Id": 981301})],
        },
    )
    db = tmp_path / "rows.sqlite"
    capture = snapshot(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            str(capture),
            "--out",
            str(db),
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
            "--exclude",
            "Closed",
            "--on-error",
            "skip",
            "--on-row-error",
            "skip-set",
        ]
    )
    raw = db.with_suffix(".sqlite.report.json").read_text(encoding="utf-8")
    assert json.loads(raw)["skipped_set_summary"] == {
        "by_cause": {"excluded": 1, "http": 3, "invalid_data": 1, "constraint": 1},
        "by_http_status": {"403": 1, "404": 1, "500": 1},
    }
    output = capsys.readouterr().out
    assert "Skipped sets (HTTP 500): 1" in output
    assert "Skipped sets (constraint): 1" in output
    assert "981301" not in raw + output and "private-payload" not in raw + output
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT Id FROM Duplicate").fetchall() == []


@pytest.mark.parametrize(("policy", "remaining"), [("skip-row", [(30,)]), ("skip-set", [])])
def test_deferred_composite_key_failure_preserves_forward_references_by_policy(
    wire: Callable, tmp_path: Path, policy: str, remaining: list[tuple[int]]
) -> None:
    metadata = (
        METADATA.replace(
            '<EntityType Name="Parent"><Key><PropertyRef Name="Id"/></Key>',
            '<EntityType Name="Parent"><Key><PropertyRef Name="Id"/>'
            '<PropertyRef Name="Region"/></Key>'
            '<Property Name="Region" Type="Edm.Int32" Nullable="false"/>',
        )
        .replace(
            '<Property Name="ParentId" Type="Edm.Int32"/>',
            '<Property Name="ParentId" Type="Edm.Int32"/>'
            '<Property Name="ParentRegion" Type="Edm.Int32"/>',
        )
        .replace(
            '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>',
            '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>'
            '<ReferentialConstraint Property="ParentRegion" ReferencedProperty="Region"/>',
        )
        .replace(
            '<EntitySet Name="Parents" EntityType="Demo.Parent"/>\n'
            '<EntitySet Name="Children" EntityType="Demo.Child"/>',
            '<EntitySet Name="Children" EntityType="Demo.Child"/>'
            '<EntitySet Name="Parents" EntityType="Demo.Parent"/>',
        )
    )
    calls, _ = wire(
        metadata,
        {
            "/Children": [
                ok(
                    {"Id": 30, "ParentId": 3, "ParentRegion": 1},
                    {"Id": 31, "ParentId": 3, "ParentRegion": 2},
                )
            ],
            "/Parents": [ok({"Id": 3, "Region": 1})],
        },
    )
    db = tmp_path / "rows.sqlite"
    populate(
        snapshot(tmp_path), db, request_options=options(), on_error="skip", on_row_error=policy
    )
    assert calls[2:] == ["/Children", "/Parents"]
    report = json.loads(db.with_suffix(".sqlite.report.json").read_text(encoding="utf-8"))
    (issue,) = report["row_errors"]
    assert issue == {
        "table": "Child",
        "page": 1,
        "row": 2,
        "constraint": "foreign_key",
        "columns": ["ParentId", "ParentRegion"],
    }
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT Id FROM Child").fetchall() == remaining
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("opt_in", [False, True])
def test_service_error_report_is_opt_in_and_value_free(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    opt_in: bool,
) -> None:
    header = "employee project header"
    filter_value = "Label eq 'fictitious-filter'"
    error = {
        "error": {
            "code": "CannotRead",
            "message": (
                f"Cannot select 'private-row-value' or key 982173 with {TOKEN} and {TENANT}. "
                f"Credential echo {quote(header, safe='')}. Query {filter_value}. "
                + "Extra context " * 40
                + "\nSecond line is private."
            ),
            "innererror": {"message": "private stack"},
        },
    }
    wire(
        METADATA,
        {
            "/Parents?%24filter=Label+eq+%27fictitious-filter%27": [(403, error, {})],
            "/Children": [ok({"Id": 2, "ParentId": None})],
        },
    )
    capture = snapshot(tmp_path)
    query_file = tmp_path / "query.json"
    query_file.write_text(json.dumps({"Parents": {"$filter": filter_value}}))
    db = tmp_path / "data.db"
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(
        [
            "populate",
            str(capture),
            "--out",
            str(db),
            "--token-stdin",
            "--header",
            f"X-Tenant:{TENANT}",
            "--header",
            f"X-Custom:{header}",
            "--query-options",
            str(query_file),
            "--on-error",
            "skip",
            *(["--report-service-errors"] if opt_in else []),
        ]
    )
    raw = db.with_suffix(".db.report.json").read_text(encoding="utf-8")
    report = json.loads(raw)
    output = capsys.readouterr()
    public = raw + output.out + output.err + caplog.text
    for value in (
        TOKEN,
        TENANT,
        header,
        quote(header, safe=""),
        "private-row-value",
        "fictitious-filter",
        "982173",
        "Second line is private",
        "private stack",
    ):
        assert value not in public
    if opt_in:
        (detail,) = report["service_errors"]
        assert {key: value for key, value in detail.items() if key != "message"} == {
            "http_status": 403,
            "set": "Parents",
            "phase": "load",
            "code": "CannotRead",
        }
        assert detail["message"].startswith("Cannot select [redacted] or key [redacted]")
        assert len(detail["message"]) == 240
    else:
        assert "service_errors" not in report and "Cannot select" not in public


def test_opt_in_probe_error_handles_legacy_odata_message(wire: Callable, tmp_path: Path) -> None:
    error = {
        "odata.error": {"code": "LegacyDenied", "message": {"value": "Access denied\nprivate"}}
    }
    wire(METADATA, {"/Parents?%24top=1": [(403, error, {})]})
    report = probe_sets(
        snapshot(tmp_path),
        request_options=options(),
        include=("^Parents$",),
        report_service_errors=True,
    )
    assert report["service_errors"] == [
        {
            "http_status": 403,
            "set": "Parents",
            "phase": "probe",
            "code": "LegacyDenied",
            "message": "Access denied",
        }
    ]


def test_opt_in_aborted_service_error_writes_failure_report(wire: Callable, tmp_path: Path) -> None:
    wire(METADATA, {"/Parents": [(401, {"error": {"code": "Expired", "message": TOKEN}}, {})]})
    db = tmp_path / "data.db"
    with pytest.raises(RequestFailure, match="401") as exc:
        populate(snapshot(tmp_path), db, request_options=options(), report_service_errors=True)
    raw = db.with_suffix(".db.failed.report.json").read_text()
    assert TOKEN not in raw + str(exc.value)
    report = json.loads(raw)
    assert report["status"] == "failed"
    assert report["service_errors"][0]["message"] == "[redacted]"
    assert report["timing"]["sets"]["Parents"]["response_seconds"] > 0
    assert not db.exists()


@pytest.mark.parametrize("excluded", [False, True])
def test_unresolved_relation_names_missing_principal_set(
    wire: Callable, tmp_path: Path, excluded: bool
) -> None:
    metadata = METADATA.replace('<Property Name="ParentId" Type="Edm.Int32"/>', "").replace(
        '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>', ""
    )
    replies = {"/Children": [ok({"Id": 3})]}
    if not excluded:
        replies.update(
            {
                "/Children?%24expand=Parent": [ok({"Id": 3, "Parent": {"Id": 5}})],
                "/Parents": [(503, {}, {})] * 3,
            }
        )
    calls, _ = wire(metadata, replies)
    db = tmp_path / "data.db"
    assert (
        populate(
            snapshot(tmp_path),
            db,
            request_options=options(),
            on_error="skip",
            exclude=("Parents",) if excluded else (),
            repair_missing_references=True,
        )
        == 1
    )
    report = json.loads(db.with_suffix(".db.report.json").read_text())
    (issue,) = report["unresolved_relationships"]
    assert issue["relationship"] and issue["source_set"] == "Parents"
    assert issue["cause"] == ("excluded" if excluded else "failed")
    assert issue.get("http_status") == (None if excluded else 503)
    assert ("/Children?%24expand=Parent" in calls) is not excluded


def test_report_timing_separates_pacing_retry_wait_and_response(
    wire: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire(
        METADATA,
        {
            "/Parents": [(429, {}, {"Retry-After": "5"}), ok({"Id": 1})],
            "/Children": [ok({"Id": 2, "ParentId": 1})],
        },
    )
    capture = snapshot(tmp_path)
    now = 100.0
    real_send: Callable[..., requests.Response] = requests.Session.send

    def advance(amount: float) -> None:
        nonlocal now
        now += amount

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        advance(0.25)
        return real_send(session, request, **kwargs)

    monkeypatch.setattr("time.sleep", advance)
    monkeypatch.setattr("time.perf_counter", lambda: now)
    monkeypatch.setattr(requests.Session, "send", send)
    db = tmp_path / "data.db"
    populate(capture, db, request_options=options(), delay=2)
    summary = json.loads(db.with_suffix(".db.report.json").read_text())["timing"]
    assert summary == {
        "duration_seconds": 9.75,
        "pacing_seconds": 6,
        "retry_wait_seconds": 3,
        "response_seconds": 0.75,
        "sets": {
            "Parents": {
                "duration_seconds": 7.5,
                "pacing_seconds": 4,
                "retry_wait_seconds": 3,
                "response_seconds": 0.5,
            },
            "Children": {
                "duration_seconds": 2.25,
                "pacing_seconds": 2,
                "retry_wait_seconds": 0,
                "response_seconds": 0.25,
            },
        },
    }


def test_progress_callback_orders_pages_retries_and_check_phase(
    wire: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real fractional seconds can contain the key prefix checked below.
    monkeypatch.setattr("time.perf_counter", lambda: 10.0)
    wire(
        METADATA,
        {
            "/Parents": [(429, {}, {"Retry-After": "4"}), ok({"Id": 982101}, link="?page=2")],
            "/Parents?page=2": [ok({"Id": 982102})],
            "/Children": [(403, {"error": {"message": TOKEN}}, {})],
        },
    )
    events: list[ProgressEvent] = []
    populate(
        snapshot(tmp_path),
        tmp_path / "rows.db",
        request_options=options(),
        delay=1,
        on_error="skip",
        progress=events.append,
    )
    assert [(event.kind, event.phase) for event in events] == [
        ("phase_started", "prepare"),
        ("plan", "prepare"),
        ("phase_started", "load"),
        ("set_started", "load"),
        ("retry_wait", "load"),
        ("page_read", "load"),
        ("page_read", "load"),
        ("set_loaded", "load"),
        ("set_started", "load"),
        ("set_skipped", "load"),
        ("phase_started", "checks"),
        ("phase_started", "publish"),
    ]
    assert events[1].set_order == ("Parents", "Children")
    assert events[1].minimum_pacing_seconds == 2
    assert (events[4].request_count, events[4].http_status, events[4].wait_seconds) == (1, 429, 4)
    assert [(event.page, event.row_count, event.request_count) for event in events[5:7]] == [
        (1, 1, 2),
        (2, 1, 3),
    ]
    assert events[7].set_number == 1 and events[7].row_count == 2
    assert events[9].set_name == "Children" and events[9].http_status == 403
    assert events[-1].request_count == 4
    assert all(value not in repr(events) for value in (TOKEN, TENANT, "98210", "?page=2"))


def test_progress_callback_distinguishes_relationship_reads(wire: Callable, tmp_path: Path) -> None:
    metadata = METADATA.replace('<Property Name="ParentId" Type="Edm.Int32"/>', "").replace(
        '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>', ""
    )
    wire(
        metadata,
        {
            "/Children?%24expand=Parent": [(500, {}, {})],
            "/Parents": [ok({"Id": 5})],
            "/Children": [ok({"Id": 3})],
        },
    )
    events: list[ProgressEvent] = []
    populate(
        snapshot(tmp_path),
        tmp_path / "rows.db",
        request_options=options(),
        on_error="skip",
        progress=events.append,
    )
    assert events[1].relationship_order == ("Children.Parent",)
    relationships = [event for event in events if event.phase == "relationships"]
    assert [event.kind for event in relationships] == [
        "phase_started",
        "relationship_started",
        "relationship_failed",
    ]
    assert relationships[-1].set_name == "Children"
    assert relationships[-1].navigation == "Parent"
    assert relationships[-1].http_status == 500


def test_progress_callback_exception_aborts_even_in_skip_mode(
    wire: Callable, tmp_path: Path
) -> None:
    wire(METADATA, {"/Parents": [ok({"Id": 1})]})
    database = tmp_path / "rows.db"

    def callback(event: ProgressEvent) -> None:
        if event.kind == "page_read":
            raise ValueError("callback stopped")

    with pytest.raises(ProgressCallbackError, match="callback failed") as exc:
        populate(
            snapshot(tmp_path),
            database,
            request_options=options(),
            on_error="skip",
            progress=callback,
        )
    assert isinstance(exc.value.__cause__, ValueError)
    assert not database.exists()


class FakeTerminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("terminal", [False, True])
def test_population_cli_progress_for_terminal_and_redirected_file(
    wire: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal: bool
) -> None:
    wire(
        METADATA,
        {
            "/Parents": [(429, {}, {"Retry-After": "3"}), ok({"Id": 1}, link="?page=2")],
            "/Parents?page=2": [ok({"Id": 2})],
            "/Children": [(403, {}, {})],
        },
    )
    capture = snapshot(tmp_path)
    now = 100.0
    real_send: Callable[..., requests.Response] = requests.Session.send

    def advance(amount: float) -> None:
        nonlocal now
        now += amount

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        advance(11)
        return real_send(session, request, **kwargs)

    monkeypatch.setattr("time.sleep", advance)
    monkeypatch.setattr("time.perf_counter", lambda: now)
    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    log_path = tmp_path / "progress.log"
    with FakeTerminal() if terminal else log_path.open("w", encoding="utf-8") as stderr:
        with monkeypatch.context() as patch:
            patch.setattr("sys.stderr", stderr)
            main(
                [
                    "populate",
                    str(capture),
                    "--out",
                    str(tmp_path / "rows.db"),
                    "--token-stdin",
                    "--header",
                    f"X-Tenant:{TENANT}",
                    "--delay",
                    "1",
                    "--on-error",
                    "skip",
                ]
            )
        if terminal:
            assert isinstance(stderr, FakeTerminal)
            output = stderr.getvalue()
    if not terminal:
        output = log_path.read_bytes().decode("utf-8")
    assert "Set order: Parents, Children" in output
    assert "At least 2 requests and 2s of pacing" in output
    assert "Parents (HTTP 429): retrying after 3s\n" in output.replace("\r\n", "\n")
    assert "Load Parents 1/2 | page 1" in output
    assert "Load Parents 1/2 | page 2" in output
    assert "ETA ~" in output and "4 requests" in output
    assert "Children (HTTP 403): HTTP request failed" in output
    assert "Checks" in output and "Publish" in output
    assert TOKEN not in output and TENANT not in output
    if terminal:
        assert "\rLoad Parents 1/2" in output
        assert output.rsplit("\r", 1)[-1] == ""
    else:
        assert all("\r" not in line for line in output.replace("\r\n", "\n").split("\n"))


@pytest.mark.parametrize("interruption", ["between_sets", "mid_set", "unauthorized", "budget"])
def test_resume_restarts_only_unfinished_sets_and_matches_a_full_run(
    wire: Callable, tmp_path: Path, interruption: str
) -> None:
    parents = ok({"Id": 12})
    children = ok({"Id": 21, "ParentId": 12}, link="?page=2")
    final_page = ok({"Id": 22, "ParentId": 12})
    wire(
        METADATA,
        {
            "/Parents": [parents],
            "/Children": [children],
            "/Children?page=2": (
                [(401, {"error": {"message": TOKEN}}, {})]
                if interruption == "unauthorized"
                else [final_page]
            ),
        },
    )
    capture = snapshot(tmp_path)
    out = tmp_path / "resumed.db"

    def interrupt(event: ProgressEvent) -> None:
        if interruption == "between_sets" and event.kind == "set_loaded":
            raise KeyboardInterrupt
        if (
            interruption == "mid_set"
            and event.kind == "page_read"
            and event.set_name == "Children"
            and event.page == 2
        ):
            raise KeyboardInterrupt

    expected_error = {
        "between_sets": KeyboardInterrupt,
        "mid_set": KeyboardInterrupt,
        "unauthorized": RequestFailure,
        "budget": RequestBudgetExceeded,
    }
    with pytest.raises(expected_error[interruption]):
        populate(
            capture,
            out,
            request_options=options(),
            resume=True,
            progress=interrupt,
            max_requests=2 if interruption == "budget" else None,
        )
    assert not out.exists()
    stage = resume_path(out)
    assert stage.is_file()
    with closing(sqlite3.connect(stage)) as db:
        assert db.execute("SELECT Id FROM Parent").fetchall() == [(12,)]
        assert db.execute("SELECT Id FROM Child").fetchall() == []
    partial = stage.read_bytes()
    assert TOKEN.encode() not in partial and TENANT.encode() not in partial

    resume_calls, _ = wire(METADATA, {"/Children": [children], "/Children?page=2": [final_page]})
    events: list[ProgressEvent] = []
    assert (
        populate(capture, out, request_options=options(), resume=True, progress=events.append) == 3
    )
    assert resume_calls == ["/Children", "/Children?page=2"]
    assert next(event for event in events if event.kind == "plan").set_order == ("Children",)
    assert not stage.exists()
    assert b"@population" not in out.read_bytes()
    report = json.loads(out.with_suffix(".db.report.json").read_bytes())
    assert report["request_count"] == 3
    assert report["resumed_sets"] == ["Parents"]
    assert set(report["timing"]["sets"]) == {"Parents", "Children"}

    wire(
        METADATA, {"/Parents": [parents], "/Children": [children], "/Children?page=2": [final_page]}
    )
    full = tmp_path / "full.db"
    assert populate(capture, full, request_options=options()) == 3
    with closing(sqlite3.connect(out)) as resumed, closing(sqlite3.connect(full)) as clean:
        assert list(resumed.iterdump()) == list(clean.iterdump())
        assert resumed.execute("PRAGMA foreign_key_check").fetchall() == []
        assert resumed.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("change", ["metadata", "selection", "query"])
def test_resume_refuses_a_changed_model_or_selection_before_reading_entities(
    wire: Callable,
    tmp_path: Path,
    change: str,
) -> None:
    wire(METADATA, {"/Parents": [ok({"Id": 1})]})
    metadata = tmp_path / "meta.edmx"
    metadata.write_text(METADATA, encoding="utf-8")
    out = tmp_path / "rows.db"
    with pytest.raises(RequestBudgetExceeded):
        populate(
            metadata, out, service_url=ROOT, request_options=options(), resume=True, max_requests=1
        )
    old = resume_path(out).read_bytes()
    calls, _ = wire(METADATA, {})
    if change == "metadata":
        metadata.write_text(METADATA + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        populate(
            metadata,
            out,
            service_url=ROOT,
            request_options=options(),
            resume=True,
            exclude=("Children",) if change == "selection" else (),
            query_options={"Parents": {"$filter": "Id eq 1"}} if change == "query" else None,
        )
    assert calls == [] and resume_path(out).read_bytes() == old


@pytest.mark.parametrize("text_key", [False, True])
def test_resume_retains_relationship_reads_and_deferred_row_positions(
    wire: Callable,
    tmp_path: Path,
    text_key: bool,
) -> None:
    metadata = (
        METADATA.replace('<Property Name="ParentId" Type="Edm.Int32"/>', "")
        .replace(
            '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>',
            "",
        )
        .replace(
            '<EntitySet Name="Parents" EntityType="Demo.Parent"/>\n'
            '<EntitySet Name="Children" EntityType="Demo.Child"/>',
            '<EntitySet Name="Children" EntityType="Demo.Child"/>'
            '<EntitySet Name="Parents" EntityType="Demo.Parent"/>',
        )
    )
    if text_key:
        metadata = metadata.replace(
            '<Property Name="Id" Type="Edm.Int32" Nullable="false"/>',
            '<Property Name="Id" Type="Edm.String" Nullable="false"/>',
            1,
        )
    valid_key, missing_key = ("known", "missing") if text_key else (18, 99)
    expanded = ok({"Id": 3, "Parent": {"Id": valid_key}}, {"Id": 4, "Parent": {"Id": missing_key}})
    children = ok({"Id": 3}, {"Id": 4})
    parents = ok({"Id": valid_key})
    wire(metadata, {"/Children?%24expand=Parent": [expanded], "/Children": [children]})
    capture = snapshot(tmp_path)
    resumed = tmp_path / "resumed.db"
    with pytest.raises(RequestBudgetExceeded):
        populate(
            capture,
            resumed,
            request_options=options(),
            on_row_error="skip-row",
            resume=True,
            max_requests=2,
        )
    calls, _ = wire(metadata, {"/Parents": [parents]})
    assert (
        populate(capture, resumed, request_options=options(), on_row_error="skip-row", resume=True)
        == 2
    )
    assert calls == ["/Parents"]
    report = json.loads(resumed.with_suffix(".db.report.json").read_bytes())
    (issue,) = report["row_errors"]
    assert (issue["constraint"], issue["page"], issue["row"]) == ("foreign_key", 1, 2)
    wire(
        metadata,
        {"/Children?%24expand=Parent": [expanded], "/Children": [children], "/Parents": [parents]},
    )
    full = tmp_path / "full.db"
    populate(capture, full, request_options=options(), on_row_error="skip-row")
    with closing(sqlite3.connect(resumed)) as resumed_db, closing(sqlite3.connect(full)) as full_db:
        assert list(resumed_db.iterdump()) == list(full_db.iterdump())


def test_resume_lock_and_cli_recovery(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls, _ = wire(METADATA, {"/Parents": [ok({"Id": 1})]})
    capture = snapshot(tmp_path)
    out = tmp_path / "rows.db"
    with population_lease(out), pytest.raises(ValueError, match="Another population"):
        populate(capture, out, request_options=options(), resume=True)
    assert calls == ["/$metadata", "/"]
    args = [
        "populate",
        str(capture),
        "--out",
        str(out),
        "--token-stdin",
        "--header",
        f"X-Tenant:{TENANT}",
        "--resume",
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    with pytest.raises(SystemExit) as stopped:
        main([*args, "--max-requests", "1"])
    assert stopped.value.code == 1
    assert "Rerun with --resume" in capsys.readouterr().err
    calls, _ = wire(METADATA, {"/Children": [ok({"Id": 2, "ParentId": 1})]})
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(args)
    assert calls == ["/Children"] and out.is_file()


def test_fetch_resumes_population_from_a_fresh_matching_capture(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire(METADATA, {"/Parents": [ok({"Id": 1})]})
    out = tmp_path / "rows.db"
    args = [
        "fetch",
        "--service-url",
        ROOT,
        "--out",
        str(out),
        "--token-stdin",
        "--header",
        f"X-Tenant:{TENANT}",
        "--resume",
        "--max-requests",
        "3",
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    with pytest.raises(SystemExit) as stopped:
        main(args)
    assert stopped.value.code == 1 and resume_path(out).is_file()
    calls, _ = wire(METADATA, {"/Children": [ok({"Id": 2, "ParentId": 1})]})
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    main(args)
    assert calls == ["/$metadata", "/", "/Children"]
    assert out.is_file() and not resume_path(out).exists()


def test_fetch_with_one_prompt_and_report(
    wire: Callable,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    calls, waits = wire(
        METADATA,
        {
            "/Parents": [(429, {"message": TOKEN}, {"Retry-After": "4"}), ok({"Id": 5})],
            "/Children": [ok({"Id": 10, "ParentId": 5}, link="Children?page=2")],
            "/Children?page=2": [ok({"Id": 11, "ParentId": 5})],
        },
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{TOKEN}\nX-Tenant:{TENANT}\n"))
    database = tmp_path / "data.db"
    capture = tmp_path / "capture"
    main(
        [
            "fetch",
            "--service-url",
            ROOT,
            "--out",
            str(database),
            "--capture-out",
            str(capture),
            "--token-stdin",
            "--header-stdin",
            "--delay",
            "1",
            "--max-requests",
            "6",
        ]
    )
    assert calls == ["/$metadata", "/", "/Parents", "/Parents", "/Children", "/Children?page=2"]
    assert waits == [1, 1, 1, 4, 1, 1]
    report = (tmp_path / "data.db.report.json").read_text()
    assert json.loads(report)["request_count"] == 4
    manifest = (capture / "manifest.json").read_text()
    output = capsys.readouterr()
    for secret in (TOKEN, TENANT):
        assert all(
            secret not in text for text in (report, manifest, output.out, output.err, caplog.text)
        )


@pytest.mark.parametrize("status", [500, 401])
def test_failed_later_page_rolls_back_its_set(
    status: int, wire: Callable, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    wire(
        METADATA,
        {
            "/Parents": [ok({"Id": 5}, link="?page=2")],
            "/Parents?page=2": [(status, {"message": TOKEN}, {})],
            "/Children": [ok({"Id": 7, "ParentId": 5})],
        },
    )
    capture = snapshot(tmp_path)
    db = tmp_path / "data.db"
    if status == 401:
        with pytest.raises(RequestFailure, match=r"401: token expired or refused") as exc:
            populate(
                capture,
                db,
                request_options=options(),
                on_error="skip",
                repair_missing_references=True,
            )
        assert TOKEN not in str(exc.value)
        assert not db.exists() and not (tmp_path / "data.db.report.json").exists()
    else:
        assert (
            populate(
                capture,
                db,
                request_options=options(),
                on_error="skip",
                repair_missing_references=True,
            )
            == 1
        )
        with closing(sqlite3.connect(db)) as loaded:
            assert loaded.execute("SELECT * FROM Parent").fetchall() == []
            assert loaded.execute("SELECT * FROM Child").fetchall() == [(7, None)]
        report = json.loads((tmp_path / "data.db.report.json").read_text())
        assert report["skipped_sets"][0]["http_status"] == 500
        assert report["repairs"] == {"Child": {"cleared": 1, "dropped": 0}}
    assert TOKEN not in capsys.readouterr().err


def test_request_budget_includes_retries(wire: Callable, tmp_path: Path) -> None:
    calls, _ = wire(METADATA, {"/Parents": [(503, {"message": TOKEN}, {"Retry-After": "1"})]})
    with pytest.raises(RequestBudgetExceeded):
        populate(
            snapshot(tmp_path),
            tmp_path / "data.db",
            request_options=options(),
            max_requests=1,
            on_error="skip",
        )
    assert calls[-1:] == ["/Parents"]


def test_exclude_and_replace_against_local_metadata(wire: Callable, tmp_path: Path) -> None:
    calls, _ = wire(METADATA, {"/Children": [ok({"Id": 3, "ParentId": 9})]})
    source = tmp_path / "schema.edmx"
    source.write_text(METADATA)
    output = tmp_path / "data.db"
    output.write_bytes(b"previous database")
    enabled = requests.Session()
    assert (
        populate(
            source,
            output,
            service_url=ROOT,
            request_options=options(),
            exclude=["^Parents$"],
            include=["ren|ents$"],
            replace=True,
            repair_missing_references=True,
            session=enabled,
        )
        == 1
    )
    enabled.close()
    assert calls == ["/Children"]
    assert (tmp_path / "data.db.previous").read_bytes() == b"previous database"
    with closing(sqlite3.connect(output)) as database:
        assert database.execute("SELECT ParentId FROM Child").fetchall() == [(None,)]


def test_failed_expand_preserves_unexpanded_set(wire: Callable, tmp_path: Path) -> None:
    metadata = METADATA.replace('<Property Name="ParentId" Type="Edm.Int32"/>', "").replace(
        '<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>', ""
    )
    wire(
        metadata,
        {
            "/Children?%24expand=Parent": [(500, {}, {})],
            "/Parents": [ok({"Id": 5})],
            "/Children": [ok({"Id": 3})],
        },
    )
    database = tmp_path / "data.db"
    assert populate(snapshot(tmp_path), database, request_options=options(), on_error="skip") == 2
    results = json.loads((tmp_path / "data.db.report.json").read_text())
    assert results["unresolved_relationships"][0]["http_status"] == 500
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM Child").fetchall() == [(3, None)]


@pytest.mark.parametrize(
    "format_name", ["fullmetadata", "minimalmetadata", "nometadata", "verbose"]
)
def test_v3_json_formats(format_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "v3.edmx"
    source.write_text("""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">
<DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Demo"
xmlns:annotation="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false" annotation:StoreGeneratedPattern="Identity"/>
</EntityType><EntityContainer Name="Api"><EntitySet Name="Items" EntityType="Demo.Item"/></EntityContainer>
</Schema></DataServices></Edmx>""")
    accept = f"application/json;odata={format_name}"

    def send(
        session: requests.Session, req: requests.PreparedRequest, **kw: object
    ) -> requests.Response:
        assert req.headers["Accept"] == accept and req.url is not None
        response = requests.Response()
        response.status_code = 200
        setattr(response, "_content_consumed", True)
        page_two = "second" in parse_qs(urlsplit(req.url).query)
        row = {"Id": 2 if page_two else 1}
        payload: dict
        if format_name == "verbose":
            inner = {"results": [row]} if page_two else {"results": [row], "__next": "?second=1"}
            payload = {"d": inner}
        else:
            payload = {"value": [row]}
            if not page_two:
                payload["odata.nextLink"] = "?second=1"
            if format_name != "nometadata":
                payload["odata.metadata"] = ROOT + "/$metadata#Items"
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    report = compile_recipe(source, tmp_path / "recipe")
    assert (
        report["entities"]["Demo.Item"]["properties"]["Id"]["store_generated_pattern"] == "Identity"
    )
    assert (
        populate(
            source,
            tmp_path / "output.db",
            service_url=ROOT,
            request_options=RequestOptions(headers={"Accept": accept}),
        )
        == 2
    )


def test_diff_reports_new_column_and_compares_recipe(tmp_path: Path) -> None:
    a, b = tmp_path / "a.edmx", tmp_path / "b.edmx"
    a.write_text(METADATA)
    b.write_text(
        METADATA.replace(
            '<Property Name="ParentId"',
            '<Property Name="Caption" Type="Edm.String"/><Property Name="ParentId"',
        )
    )
    recipe = tmp_path / "recipe"
    compile_recipe(b, recipe)
    result = compare(a, recipe)
    assert [entry["column"] for entry in result["columns"]["only_right"]] == ["Caption"]
    assert not result["relationships"]["only_right"]


def test_required_reference_repair_repeats_to_a_fixed_point() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE A(id INTEGER PRIMARY KEY);
            CREATE TABLE B(x INTEGER, y INTEGER, parent INTEGER NOT NULL REFERENCES A(id),
                           PRIMARY KEY(x,y)) WITHOUT ROWID;
            CREATE TABLE C(id INTEGER PRIMARY KEY,x INTEGER,y INTEGER,
                           FOREIGN KEY(x,y) REFERENCES B(x,y));
            BEGIN;
            PRAGMA defer_foreign_keys = ON;
            INSERT INTO B VALUES (1,2,3);
            INSERT INTO C VALUES (4,1,2);
        """)
        repairs = repair_references(db)
        db.commit()
        assert db.execute("SELECT * FROM C").fetchall() == [(4, None, None)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert repairs == {"B": {"cleared": 0, "dropped": 1}, "C": {"cleared": 1, "dropped": 0}}


def test_failed_replacement_preserves_the_existing_output(wire: Callable, tmp_path: Path) -> None:
    wire(METADATA, {"/Parents": [(500, {}, {})]})
    capture = snapshot(tmp_path)
    output = tmp_path / "data.db"
    output.write_bytes(b"old contents")
    with pytest.raises(RequestFailure, match="500"):
        populate(capture, output, request_options=options(), replace=True)
    assert output.read_bytes() == b"old contents"
    assert not (tmp_path / "data.db.previous").exists()


def test_caller_session_transport_errors_are_redacted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = requests.Session()
    session.headers["X-Tenant"] = TENANT
    source = tmp_path / "schema.edmx"
    source.write_text(METADATA)

    def request(url: str, **kw: object) -> requests.Response:
        raise requests.ConnectionError(f"{TOKEN}: {TENANT}")

    monkeypatch.setattr(session, "get", request)
    try:
        with pytest.raises(RequestFailure, match="ConnectionError") as exc:
            populate(source, tmp_path / "data.db", service_url=ROOT, token=TOKEN, session=session)
        assert TOKEN not in str(exc.value) and TENANT not in str(exc.value)
        assert exc.value.__suppress_context__
        assert "Authorization" not in session.headers
        assert session.auth is None
    finally:
        session.close()


def test_opt_in_proxy_and_ca_bundle_survive_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proxy = "http://proxy.example:8080"
    ca = tmp_path / "corporate-ca.pem"
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca))
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))

    def send(
        session: requests.Session, req: requests.PreparedRequest, **kw: object
    ) -> requests.Response:
        assert req.headers["Authorization"] == "Bearer " + TOKEN
        assert kw["verify"] == str(ca)
        assert isinstance(proxies := kw["proxies"], dict) and proxies["https"] == proxy
        response = requests.Response()
        response.status_code = 200
        response._content = (
            METADATA.encode() if req.url and req.url.endswith("/$metadata") else b'{"value":[]}'
        )
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=2,
        request_options=RequestOptions(TOKEN, trust_env=True),
    )
