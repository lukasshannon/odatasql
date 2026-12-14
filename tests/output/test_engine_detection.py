"""Offline engine detection, ranking and compatibility regressions."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.capture.generic import capture_service
from odatasql.cli import main
from odatasql.http import RequestOptions
from odatasql.populate import populate
from odatasql.provenance.detection import detect, markdown
from odatasql.provenance.evidence import body_signals, capture_evidence
from odatasql.provenance.rules import ENGINES
from odatasql.provenance.source import source_report
from odatasql.sqlite.population_resume import merge_checkpoint_metrics
from odatasql.sqlite.recipe import compile_recipe

NS = "http://docs.oasis-open.org/odata/ns/"


def xml(attributes: str = "", extra: str = "", columns: str = "") -> str:
    return f"""<Edmx xmlns="{NS}edmx" xmlns:h="urn:example:store" Version="4.01">
    <DataServices><Schema Namespace="Library" xmlns="{NS}edm" {attributes}>
    {extra}<EntityType Name="Book"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{columns}
    </EntityType><EntityContainer Name="Catalog"><EntitySet Name="Books" EntityType="Library.Book"/>
    </EntityContainer></Schema></DataServices></Edmx>"""


def source(document: str) -> dict:
    return source_report([(document, {})])


@pytest.mark.parametrize("engine", ENGINES)
def test_explicit_product_is_distinct_from_chosen_dialect(engine: str) -> None:
    result = detect(source(xml(f'h:DatabaseEngine="{engine}"')))
    assert result["source_engine"]["status"] == "observed"
    assert result["detected_engine"]["name"] == result["target_dialect"] == engine
    assert result["engine_candidates"][0]["score"] == 100


@pytest.mark.parametrize(
    ("attributes", "framework"),
    [
        (
            'xmlns:f="http://schemas.microsoft.com/ado/2013/11/edm/customannotation" f:UseClrTypes="true"',
            "entity-framework",
        ),
        ('h:Assembly="EntityFramework, Version=6.0.0.0"', "ef6"),
        ('h:Provider="Microsoft.EntityFrameworkCore"', "ef-core"),
        ('xmlns:sap="http://www.sap.com/Protocols/SAPData" sap:label="Catalog"', "sap-gateway"),
        ('h:Framework="org.apache.olingo.server"', "apache-olingo"),
    ],
)
def test_framework_does_not_imply_database(attributes: str, framework: str) -> None:
    result = detect(source(xml(attributes)))
    assert result["framework"]["name"] == framework
    assert result["engine_candidates"] == []
    assert result["source_engine"]["name"] == "sqlite"
    assert result["source_engine"]["status"] == "defaulted"


def test_correlated_observations_and_close_scores_do_not_create_confidence() -> None:
    repeated = "".join(
        f'<Property Name="Stamp{i}" Type="Edm.DateTimeOffset" h:StoreType="datetime2(7)"/>'
        for i in range(20)
    )
    model = source(xml(columns=repeated))
    result = detect(model)
    candidate = result["engine_candidates"][0]
    assert candidate["score"] == 50 and len(candidate["support"]) == 20
    assert result["detected_engine"]["confidence"] == "moderate"
    result = detect(model, capture=["driver.postgresql"] * 10)
    assert result["detected_engine"]["status"] == "defaulted"
    assert result["detected_engine"]["confidence"] == "none"
    assert [c["name"] for c in result["engine_candidates"]] == ["postgresql", "sqlserver"]
    strong = detect(model, capture=["driver.sqlserver"] * 10)
    assert strong["source_engine"]["confidence"] == "high"
    assert strong["engine_candidates"][0]["score"] == 100


def test_ambiguous_shared_type_has_no_arbitrary_winner() -> None:
    model = source(xml(columns='<Property Name="Title" Type="Edm.String" h:StoreType="longtext"/>'))
    report = detect(model)
    assert [c["name"] for c in report["engine_candidates"]] == ["mariadb", "mysql"]
    assert report["detected_engine"]["status"] == "defaulted"
    assert detect(model, capture=["driver.mariadb"])["source_engine"]["name"] == "mariadb"


def test_conflicting_products_and_override_retain_both_explanations() -> None:
    model = source(
        xml(
            'h:DatabaseEngine="Oracle"',
            '<Annotation Term="Example.DatabaseProduct"><String>PostgreSQL</String></Annotation>',
        )
    )
    first = detect(model)
    assert first["source_engine"]["status"] == "defaulted"
    ids = {item["id"] for item in first["evidence"]}
    a, b = first["engine_candidates"]
    assert a["support"] == b["contradictions"]
    assert b["support"] == a["contradictions"]
    assert set(a["support"] + b["support"]) == ids
    override = detect(model, engine="hana", dialect="sqlite")
    for key in ("detected_engine", "engine_candidates", "evidence"):
        assert override[key] == first[key]
    assert override["source_engine"] == {"name": "hana", "status": "overridden"}
    assert override["target_dialect"] == "sqlite"
    assert "Conflicts with" in markdown(override)


def test_contradictory_drivers_and_untrusted_signals() -> None:
    manifest = {
        "requests": [
            {"signals": ["driver.sqlserver", "product.oracle", "confidential", 5]},
            {"response_headers": {"Server": "PostgreSQL"}, "external_metadata": True},
            {"response_headers": {"X-Powered-By": "ASP.NET", "X-Test": "private"}},
        ]
    }
    signals = capture_evidence(manifest)
    assert signals == {"aspnet.header", "driver.sqlserver"}
    report = detect(source(xml()), capture=signals, population=["driver.postgresql"])
    assert report["source_engine"]["status"] == "defaulted"
    assert all(c["weights"]["conflicting_driver"] == -50 for c in report["engine_candidates"])
    assert report == detect(
        source(xml()), population=["driver.postgresql"], capture=sorted(signals)
    )
    assert "private" not in json.dumps(report)


def test_error_and_payload_signatures_do_not_retain_literals() -> None:
    body = {
        "error": {
            "message": "private value",
            "innererror": {"type": "Npgsql.PostgresException", "message": "private key"},
        }
    }
    signals = body_signals(json.dumps(body).encode(), error=True)
    assert {"driver.postgresql", "error.inner", "error.odata"} <= signals
    rows = {
        "d": {
            "results": [
                {
                    "Id": "123456789",
                    "$type": "Demo.Book, Microsoft.EntityFrameworkCore",
                    "Title": "Secret Oracle ",
                    "Stamp": "2024-01-01T00:00:00.1234567Z",
                }
            ]
        }
    }
    observed = body_signals(json.dumps(rows).encode(), error=False)
    assert {
        "json.verbose",
        "json.trailing-space",
        "json.fraction-7",
        "json.offset",
        "efcore.assembly",
    } <= observed
    report = detect(source(xml()), capture=signals, population=observed)
    assert report["source_engine"]["name"] == "postgresql"
    for term in ("private", "123456789", "Secret", "Demo.Book", "2024-01-01", "Oracle"):
        assert term not in json.dumps(report) + markdown(report)
    for invalid in (b"{", b'{"error":[]}', b"[]", b'{"value":[null]}'):
        assert not body_signals(invalid, error=True)


def test_cli_target_planning_does_not_change_sql(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "model.edmx"
    file.write_bytes(xml('h:DatabaseEngine="PostgreSQL"').encode())
    args = ["detect", str(file), "--format", "json", "--engine", "sqlserver", "--dialect", "oracle"]
    main(args)
    first = capsys.readouterr().out
    main(args)
    assert capsys.readouterr().out == first
    report = json.loads(first)
    assert report["target_dialect"] == "oracle"
    assert report["source_engine"]["name"] == "sqlserver"
    assert report["detected_engine"]["name"] == "postgresql"
    original = tmp_path / "first"
    other = tmp_path / "second"
    compiled = compile_recipe(file, original)
    assert compiled["provenance"]["target_dialect"] == "sqlite"
    main(["compile", str(file), "--engine", "hana", "--dialect", "sqlite", "--out", str(other)])
    assert (other / "schema.sql").read_bytes() == (original / "schema.sql").read_bytes()
    for name in ("schema.html", "schema.md"):
        text = (other / name).read_text("utf8")
        assert "Engine provenance" in text and "hana" in text and "postgresql" in text
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((other / "schema.sql").read_text("utf8"))
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with pytest.raises(SystemExit):
        main(["compile", str(file), "--dialect", "oracle", "--out", str(other)])


def test_passive_capture_offline_replay_and_population(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Observe an existing request failure without probing or storing any message or sample."""
    root = "https://fictional.example/odata"
    token = "example-token-12345"
    tenant = "private-tenant"
    secret = "private-record"
    calls = []
    options = RequestOptions(token, {"X-Tenant": tenant})

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.method == "GET" and request.url
        assert request.headers["Authorization"] == "Bearer " + token
        route = request.url.removeprefix(root)
        calls.append(route)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.headers["X-Tenant"] = tenant
        response.headers["Set-Cookie"] = token
        setattr(response, "_content_consumed", True)
        if route == "/$metadata":
            response.headers["Content-Type"] = "application/xml"
            response.headers["OData-Version"] = "4.01"
            response.headers["X-Powered-By"] = "ASP.NET"
            response._content = xml(columns='<Property Name="Title" Type="Edm.String"/>').encode()
        elif route == "/":
            response._content = b'{"value":[{"name":"Books","url":"Books","kind":"EntitySet"}]}'
        elif route == "/Books?$top=0":
            response.status_code = 403
            response._content = json.dumps(
                {
                    "error": {
                        "message": secret + " " + token,
                        "innererror": {"type": "Npgsql.PostgresException"},
                    }
                }
            ).encode()
        else:
            assert route == "/Books"
            response.headers["Server"] = "PostgreSQL"
            response._content = json.dumps(
                {"value": [{"Id": 14379, "Title": secret + "  "}]}
            ).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    capture = capture_service(
        root, tmp_path / "capture", mode="full", max_requests=3, delay=1, request_options=options
    )
    assert calls == ["/$metadata", "/", "/Books?$top=0"]
    manifest = (capture / "manifest.json").read_text("utf8")
    assert "driver.postgresql" in manifest
    assert all(value not in manifest for value in (token, tenant, secret))
    main(["detect", str(capture), "--format", "json"])
    result = json.loads(capsys.readouterr().out)
    assert result["source_engine"]["name"] == "postgresql"
    assert result["source_engine"]["confidence"] == "moderate"
    assert result["framework"]["name"] == "aspnet"
    compiled = compile_recipe(capture, tmp_path / "out")
    assert compiled["provenance"]["evidence"] == result["evidence"]
    assert compiled["provenance"]["target_dialect"] == "sqlite"
    assert len(calls) == 3
    out = tmp_path / "snapshot.sqlite"
    assert populate(capture, out, request_options=options, max_requests=1) == 1
    assert calls[3:] == ["/Books"]
    report = json.loads((tmp_path / "snapshot.sqlite.report.json").read_bytes())
    assert report["request_count"] == 1
    assert "json.trailing-space" in report["signals"]
    updated = report["provenance"]
    assert updated["detected_engine"]["confidence"] == "high"
    assert updated["target_dialect"] == "sqlite"
    assert all(value not in json.dumps(updated) for value in (token, tenant, secret, "14379"))
    with closing(sqlite3.connect(out)) as db:
        assert db.execute("SELECT Id, Title FROM Book").fetchone() == (14379, secret + "  ")
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_passive_signals_survive_checkpoint_merge() -> None:
    prior = {"signals": ["driver.postgresql", "untrusted"], "timing": {"sets": {}}}
    latest = {"signals": ["json.offset"], "timing": {"sets": {}}}
    assert merge_checkpoint_metrics(prior, latest)["signals"] == [
        "driver.postgresql",
        "json.offset",
    ]


def test_legacy_facts_and_v3_error_anatomy() -> None:
    legacy = """<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">
    <DataServices><Schema Namespace="Demo" xmlns="http://schemas.microsoft.com/ado/2009/11/edm"
    xmlns:ef="http://schemas.microsoft.com/ado/2013/11/edm/customannotation"
    xmlns:gen="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
    <EntityType Name="Book" ef:ClrType="Demo.Book, Example">
    <Property Name="Version" Type="Edm.Binary" ConcurrencyMode="Fixed" gen:StoreGeneratedPattern="Computed"/>
    </EntityType><EntityContainer Name="LibraryDbContext" ef:UseClrTypes="true"/>
    </Schema></DataServices></Edmx>"""
    model = source(legacy)
    weak = detect(model)
    assert weak["framework"]["name"] == "entity-framework"
    assert weak["detected_engine"]["confidence"] == "low"
    signals = body_signals(
        b'{"odata.error":{"innererror":{"type":"Microsoft.Data.SqlClient.SqlException","message":"SQL Server error"}}}',
        error=True,
    )
    assert "driver.sqlserver" in signals and "error.sqlserver" not in signals
    strong = detect(model, capture=signals)
    assert strong["engine_candidates"][0]["score"] == 60
    assert strong["detected_engine"]["confidence"] == "moderate"


def test_direct_declaration_and_inconsistent_driver_are_both_visible() -> None:
    result = detect(source(xml('h:DatabaseEngine="PostgreSQL"')), capture=["driver.sqlserver"])
    assert result["source_engine"]["name"] == "postgresql"
    assert result["source_engine"]["status"] == "observed"
    assert result["source_engine"]["confidence"] == "moderate"
    assert result["engine_candidates"][0]["contradictions"] == ["capture/driver.sqlserver"]
    assert result["engine_candidates"][1]["weights"]["incompatible_product"] == -100


def test_azure_sql_is_compatible_with_sql_server_family() -> None:
    result = detect(
        source(xml('h:DatabaseEngine="SQL Server" h:DatabaseProduct="Azure SQL"')),
        capture=["driver.sqlserver"],
    )
    assert result["source_engine"]["name"] == "azure-sql"
    assert not any(item["contradictions"] for item in result["engine_candidates"])


def test_numeric_shape_does_not_identify_database() -> None:
    values = body_signals(b'{"value":[{"Amount":42.100,"Tax":"123.4500"}]}', error=False)
    assert {"json.decimal-scale-3", "json.decimal-scale-4"} <= values
    report = detect(source(xml()), population=values)
    assert not report["engine_candidates"]
    assert report["detected_engine"]["status"] == "defaulted"
    assert not any(text in json.dumps(report) for text in ("42.100", "123.4500"))
