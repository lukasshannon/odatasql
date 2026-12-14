"""Offline service experiments and optional SQL Server behavioral replay."""

import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
import requests

from odatasql.cli import main
from odatasql.engines.sqlserver.database import database
from odatasql.http import RequestOptions
from odatasql.reconstruct import reconstruct

ROOT = "https://fixture.example/odata"
MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.0">
<DataServices><Schema Namespace="Demo" xmlns="http://docs.oasis-open.org/odata/ns/edm">
<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false"/>
<Property Name="Label" Type="Edm.String"/>
<Property Name="Price" Type="Edm.Decimal" Precision="16" Scale="5"/>
<Property Name="Stamp" Type="Edm.DateTimeOffset" Precision="7"/>
</EntityType>
<EntityContainer Name="Store"><EntitySet Name="Items" EntityType="Demo.Item"/></EntityContainer>
</Schema></DataServices></Edmx>"""
TOKEN = "private-bearer-test"
ROW = {
    "Id": 35112342,
    "Label": "private-source-text",
    "Price": "7361.28000",
    "Stamp": "2025-10-12T13:14:15.1234567+03:00",
}


class Service:
    """Simulate a service with non-default sorting and sensitive error messages."""

    def __init__(self, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = path
        self.metadata = path / "model.edmx"
        self.metadata.write_text(MODEL, encoding="utf8")
        self.calls: list[dict] = []
        self.waits: list[float] = []
        self.statuses: list[int] = []
        self.ignore = False
        monkeypatch.setattr("time.sleep", self.waits.append)
        monkeypatch.setattr(requests.Session, "send", self.send)

    def send(self, request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        assert request.url and request.method == "GET" and kwargs["allow_redirects"] is False
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        assert all(str(v) not in request.url for v in ROW.values())
        url = urlsplit(request.url)
        query = dict(parse_qsl(url.query))
        self.calls.append(query)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        if url.path == "/odata/$metadata":
            response.headers["Content-Type"] = "application/xml"
            response._content = MODEL.encode()
            return response
        if url.path == "/odata/":
            response._content = b'{"value":[{"name":"Items","url":"Items"}]}'
            return response
        assert url.path == "/odata/Items"
        rows = [ROW]
        if query:
            assert query["$top"] == "1"
            assert set(query) <= {"$top", "$select", "$filter", "$orderby"}
            if self.statuses:
                response.status_code = self.statuses.pop(0)
                response.headers["Retry-After"] = "5"
            if query["$select"].startswith("__"):
                response.status_code = 400
            if not self.ignore and query.get("$filter") in {
                "1 eq 0",
                "'e' eq 'é'",
                "'Z' lt 'a'",
                "'x' eq 'x '",
            }:
                rows = []
            if query.get("$orderby") == "Label desc":
                rows = [{"Label": None}]
        payload = (
            {"value": rows}
            if response.status_code == 200
            else {"error": {"message": "SQL Server " + TOKEN + str(ROW)}}
        )
        response._content = json.dumps(payload).encode()
        return response

    def run(self, **kwargs: Any) -> dict:
        report = reconstruct(
            self.metadata,
            self.path / "out",
            service_url=ROOT,
            options=RequestOptions(TOKEN),
            probe=True,
            delay=0,
            **kwargs,
        )
        return report["provenance"]["behavior"]


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Service:
    return Service(tmp_path, monkeypatch)


@pytest.mark.parametrize("budget,expected", [(3, False), (10, True)])
def test_portable_collation_requires_consistent_evidence(
    service: Service, budget: int, expected: bool
) -> None:
    service.run(dialect="sqlite", with_data=True, probe_budget=budget)
    with closing(sqlite3.connect(service.path / "out/data.sqlite")) as db:
        assert db.execute("SELECT Label='PRIVATE-SOURCE-TEXT' FROM Item").fetchone() == (
            int(expected),
        )
        assert db.execute("SELECT 'É'='é' COLLATE NOCASE").fetchone() == (0,)
        assert db.execute("SELECT sum(attempts) FROM __odatasql_probes").fetchone() == (budget,)
        assert db.execute(
            "SELECT collation_name FROM __odatasql_columns WHERE column_name='Label'"
        ).fetchone() == ("NOCASE" if expected else "BINARY",)


@pytest.mark.skipif(
    not os.getenv("ODATASQL_TEST_POSTGRES"), reason="requires disposable PostgreSQL"
)
def test_postgres_probe_replay(service: Service) -> None:
    from odatasql.engines.native.operations import database as native_database

    service.run(dialect="postgresql", schema="sample_" + uuid.uuid4().hex, with_data=True)
    result = native_database(service.path / "out", os.environ["ODATASQL_TEST_POSTGRES"], load=True)
    assert result["passed"]
    checks = {r["id"]: r for r in result["behavior"]}
    assert checks["nulls_first"]["target"] is False
    assert checks["timestamp"]["target"] is False
    assert checks["decimal"]["target"] is True


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_innodb_probe_replay(service: Service, dialect: str) -> None:
    from odatasql.engines.native.operations import database as native_database

    connection = os.environ.get("ODATASQL_TEST_" + dialect.upper())
    if not connection:
        pytest.skip("requires disposable database server")
    service.run(dialect=dialect, schema="sample_" + uuid.uuid4().hex, with_data=True)
    result = native_database(service.path / "out", connection, load=True)
    assert result["passed"]
    checks = {r["id"]: r for r in result["behavior"]}
    assert checks["nulls_first"]["target"] is True
    assert checks["case"]["target"] is False
    assert checks["trailing_space"]["target"] is False
    assert checks["decimal"]["target"] is True


def test_observations_and_sqlite_replay(service: Service) -> None:
    evidence = service.run(probe_errors=True)
    assert evidence["requests"] == 11
    assert "error.sqlserver" in evidence["signals"]
    assert service.waits == [1] * 11
    assert evidence["nulls_first"] is False
    assert evidence["samples"] == {
        "Price": {"encoding": "string", "digits": 9, "scale": 5},
        "Stamp": {"encoding": "offset", "fractional_digits": 7},
    }
    assert evidence["probes"][-1]["outcome"] == "rejected"
    results = {item["id"]: item["status"] for item in evidence["verification"]}
    assert results == {
        "case": "different",
        "accent": "match",
        "trailing_space": "match",
        "mixed_case_order": "different",
        "decimal": "different",
        "timestamp": "unknown",
        "nulls_first": "different",
    }
    for path in (service.path / "out").iterdir():
        assert all(str(v).encode() not in path.read_bytes() for v in (TOKEN, *ROW.values()))


@pytest.mark.parametrize("limit", [0, 1, 2, 3, 10])
def test_attempt_budget(service: Service, limit: int) -> None:
    service.statuses = [429]
    evidence = service.run(probe_budget=limit)
    assert len(service.calls) == evidence["requests"] == limit
    assert sum(p["requests"] for p in evidence["probes"]) == limit
    assert service.waits == ([1, 5] + [1] * 10)[:limit]
    assert not any(p["category"] == "error" for p in evidence["probes"])


@pytest.mark.parametrize("dialect", ["sqlite", "sqlserver"])
def test_capture_load_and_probe_share_budget_and_samples(service: Service, dialect: str) -> None:
    plan = reconstruct(
        None,
        service.path / "live",
        service_url=ROOT,
        dialect=dialect,
        options=RequestOptions(TOKEN),
        probe=True,
        with_data=True,
        max_requests=5,
    )
    evidence = plan["provenance"]["behavior"]
    assert len(service.calls) == 5 and evidence["requests"] == 2
    assert service.calls[3]["$select"] == "Id"
    assert evidence["reused_samples"] == ["Price", "Stamp"]
    assert evidence["samples"]["Price"]["scale"] == 5


def test_cli(
    service: Service, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    out = service.path / "cli"
    main(
        [
            "reconstruct",
            str(service.metadata),
            "--out",
            str(out),
            "--token-stdin",
            "--service-url",
            ROOT,
            "--probe",
            "--probe-budget",
            "3",
        ]
    )
    assert len(service.calls) == 3
    console = capsys.readouterr().out
    assert "Behavior differs for case" in console
    assert "Behavioral probes" in (out / "schema.html").read_text(encoding="utf8")
    assert TOKEN not in console


def test_opt_in(service: Service) -> None:
    with pytest.raises(ValueError, match="also requires"):
        reconstruct(service.metadata, service.path / "unsafe", probe_errors=True)
    with pytest.raises(ValueError, match="override"):
        reconstruct(
            service.metadata,
            service.path / "unsafe",
            probe=True,
            service_url=ROOT,
            options=RequestOptions(headers={"X-HTTP-Method-Override": "DELETE"}),
        )
    reconstruct(service.metadata, service.path / "normal", service_url=ROOT)
    assert not service.calls


def test_ignored_filter_and_unauthorized(service: Service) -> None:
    service.ignore = True
    service.statuses = [200, 200, 401]
    report = service.run(probe_errors=True)
    assert len(service.calls) == 3
    assert not report["verification"]
    assert all(not p["executed"] for p in report["probes"] if p["category"] == "comparison")
    assert TOKEN not in json.dumps(report)


@pytest.mark.skipif(
    not os.getenv("ODATASQL_TEST_CONNECTION"), reason="requires disposable SQL Server"
)
@pytest.mark.parametrize("dialect", ["sqlserver", "azure-sql"])
def test_database_behavior(service: Service, dialect: str) -> None:
    service.run(dialect=dialect, schema="behavior_" + uuid.uuid4().hex, with_data=True)
    out = service.path / "out"
    for load in (True, False):
        result = database(out, os.environ["ODATASQL_TEST_CONNECTION"], load=load)
        assert result["passed"]
        checks = {check["id"]: check for check in result["behavior"]}
        assert checks["timestamp"]["target"] and checks["decimal"]["target"]
        assert checks["nulls_first"]["status"] == "different"
        assert checks["trailing_space"]["status"] == "different"
        assert len(checks) == 7
        assert "different" in (out / "verification.md").read_text(encoding="utf8")
