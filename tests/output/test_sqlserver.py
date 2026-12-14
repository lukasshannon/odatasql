"""Exercise SQL Server recipes offline and against an opt-in, disposable test database."""

import json
import os
import uuid
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.cli import main
from odatasql.engines.sqlserver.container import trial
from odatasql.engines.sqlserver.database import database, execute
from odatasql.engines.sqlserver.profile import quote
from odatasql.http import RequestOptions
from odatasql.reconstruct import reconstruct

MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema Namespace="Demo" xmlns="http://docs.oasis-open.org/odata/ns/edm"
 xmlns:d="urn:example" d:DatabaseEngine="SQL Server"
 xmlns:g="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
<EntityType Name="Order"><Key><PropertyRef Name="Id"/><PropertyRef Name="Zone"/></Key>
<Property Name="Id" Type="Edm.Int64" Nullable="false" g:StoreGeneratedPattern="Identity"/>
<Property Name="Zone" Type="Edm.Int32" Nullable="false"/>
<Property Name="Version" Type="Edm.Binary" MaxLength="8" g:StoreGeneratedPattern="Computed" ConcurrencyMode="Fixed"/>
<Property Name="Stamp" Type="Edm.DateTimeOffset" Precision="7"/>
<Property Name="Precise" Type="Edm.DateTimeOffset" Precision="12"/>
<Property Name="Cost" Type="Edm.Decimal" Precision="38" Scale="8"/>
<Property Name="Large" Type="Edm.Decimal" Precision="44" Scale="4"/>
<Property Name="When" Type="Edm.Date"/>
<Property Name="Period" Type="Edm.Duration" Precision="10"/>
<Property Name="Clock" Type="Edm.TimeOfDay" Precision="7"/>
<Property Name="Code" Type="Edm.String" MaxLength="4" FixedLength="true"/>
<Property Name="Notes" Type="Edm.String"/>
<Property Name="Valid" Type="Edm.Boolean"/>
<Property Name="Reading" Type="Edm.Double"/>
<Property Name="Uid" Type="Edm.Guid"/>
<Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/>
</EntityType>
<EntityType Name="Line"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false"/>
<Property Name="ParentId" Type="Edm.Int64" Nullable="false"/>
<Property Name="Zone" Type="Edm.Int32" Nullable="false"/>
<NavigationProperty Name="Parent" Type="Demo.Order" Nullable="false">
<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>
<ReferentialConstraint Property="Zone" ReferencedProperty="Zone"/>
</NavigationProperty></EntityType>
<EntityContainer Name="Store">
<EntitySet Name="Orders" EntityType="Demo.Order"/>
<EntitySet Name="Lines" EntityType="Demo.Line"/>
</EntityContainer></Schema></DataServices></Edmx>"""
NOTE = "  e\u0301 🌳\x00' ; DROP TABLE x; --\nGO\n  "
ORDER: dict = {
    "Id": "9223372036854775806",
    "Zone": 1,
    "Version": "AP8B",
    "Stamp": "2020-01-01T05:06:07.1234567+05:30",
    "Precise": "2022-02-03T01:02:03.123456789012-04:00",
    "Cost": "123456789012345678901234567890.12345600",
    "Large": "1234567890123456789012345678901234567890.1000",
    "When": "0001-01-01",
    "Period": "P3DT0.000000001S",
    "Clock": "23:59:59.9999999",
    "Code": "AB  ",
    "Notes": NOTE,
    "Valid": True,
    "Reading": 1.25,
    "Uid": "D997CC99-2F9A-413B-A52A-424F26377555",
    "Tags": ["alpha", "β"],
}
LINE = {"Id": 3, "ParentId": ORDER["Id"], "Zone": 1}
SECOND = {
    **ORDER,
    "Id": "17",
    "Notes": None,
    "Version": "",
    "Stamp": "2021-05-05T00:00:00Z",
    "Tags": [""],
    "Valid": False,
}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Create an independently authored OData model and two local data streams."""
    metadata = tmp_path / "source.edmx"
    metadata.write_bytes(MODEL.encode())
    (tmp_path / "Orders.jsonl").write_text(json.dumps(ORDER) + "\n" + json.dumps(SECOND) + "\n")
    (tmp_path / "Lines.jsonl").write_text(json.dumps(LINE) + "\n")
    return metadata


def test_exact_sql_and_determinism(source: Path, tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    plan = reconstruct(source, first, rows=tmp_path)
    reconstruct(source, second, rows=tmp_path)
    assert {p.name: p.read_bytes() for p in first.iterdir()} == {
        p.name: p.read_bytes() for p in second.iterdir()
    }
    assert plan["dialect"] == "sqlserver"
    columns = plan["tables"]["Order"]["columns"]
    assert columns["Cost"]["type"] == "decimal(38,8)"
    assert columns["Stamp"]["type"] == "datetimeoffset(7)"
    assert columns["Code"]["type"] == "nchar(4)"
    assert columns["Id"]["identity"]
    assert "rowversion" in columns["Version"]["alternatives"]
    for name in ("Precise", "Large"):
        assert columns[name]["type"] == "nvarchar(max)"
        assert columns[name]["limitations"]
    script = (first / "reconstruct.sql").read_text("utf8")
    assert "SET IDENTITY_INSERT [odata].[Order] ON" in script
    assert "0x00ff01" in script
    assert "DROP TABLE x" not in script
    assert "PRIMARY KEY ([Id], [Zone])" in script
    assert "WITH CHECK ADD FOREIGN KEY" in script
    assert script.index("INSERT INTO") < script.index("WITH CHECK ADD")
    assert quote("a]b") == "[a]]b]"
    for name in ("mapping.json", "schema.md", "schema.html", "provenance.json", "provenance.md"):
        text = (first / name).read_text("utf8")
        for secret in ("DROP TABLE x", ORDER["Cost"], ORDER["Stamp"], ORDER["Large"]):
            assert secret not in text
    with pytest.raises(ValueError, match="new output"):
        reconstruct(source, first)


def test_reject_runtime_subtype(source: Path, tmp_path: Path) -> None:
    """Never silently drop properties that belong to a different runtime type."""
    row = {**ORDER, "@odata.type": "#Demo.SpecialOrder", "Extra": 42}
    (tmp_path / "Orders.jsonl").write_text(json.dumps(row))
    with pytest.raises(ValueError, match="Runtime entity type"):
        reconstruct(source, tmp_path / "derived", rows=tmp_path)


def test_fail_closed_and_azure_target(source: Path, tmp_path: Path) -> None:
    plan = reconstruct(source, tmp_path / "azure", dialect="azure-sql")
    assert plan["dialect"] == "azure-sql"
    assert plan["provenance"]["detected_engine"]["name"] == "sqlserver"
    secret = "private-bad-number"
    (tmp_path / "Orders.jsonl").write_text(json.dumps({**ORDER, "Cost": secret}))
    with pytest.raises(ValueError, match="Cost") as error:
        reconstruct(source, tmp_path / "bad", rows=tmp_path)
    assert secret not in str(error.value)
    assert not (tmp_path / "bad").exists()


@pytest.mark.skipif(
    not os.getenv("ODATASQL_TEST_CONNECTION"), reason="requires disposable SQL Server database"
)
@pytest.mark.parametrize("dialect", ["sqlserver", "azure-sql"])
def test_sql_server_integration(source: Path, tmp_path: Path, dialect: str) -> None:
    """Use a unique schema in an explicitly configured test database."""
    pyodbc = pytest.importorskip("pyodbc")
    connection = os.environ["ODATASQL_TEST_CONNECTION"]
    out = tmp_path / "native"
    schema = "odata_test_" + uuid.uuid4().hex
    reconstruct(source, out, dialect=dialect, schema=schema, rows=tmp_path)
    result = database(out, connection, load=True)
    assert result["passed"], result
    assert result["tables"]["Order"]["actual"] == 2
    assert result["tables"]["Order__Tags"]["actual"] == 3
    assert database(out, connection, load=True)["operation"] == "verify"
    with closing(pyodbc.connect(connection, autocommit=True)) as db:
        table = f"[{schema}].[Order]"
        assert (
            db.execute(
                f"SELECT COUNT(*) FROM {table} WHERE Id=17 AND DATALENGTH(Version)=0 AND Notes IS NULL"
            ).fetchval()
            == 1
        )
        with pytest.raises(pyodbc.Error):
            db.execute(f"INSERT INTO [{schema}].[Line] VALUES(5,17,2)")
        db.execute(f"UPDATE {table} SET Cost=0,Stamp=SWITCHOFFSET(Stamp,'+00:00') WHERE Zone=1")
        report = database(out, connection)
        assert not report["passed"]
        assert report["tables"]["Order"]["mismatches"] == {"Stamp": 1, "Cost": 2}
        assert report["tables"]["Order"]["mismatch_kinds"]["Stamp"] == {"offset": 1}
        assert ORDER["Cost"] not in json.dumps(report)
        db.execute(f"ALTER TABLE {table} ADD Unexpected int")
        assert database(out, connection)["structure"]


def test_paginated_read_only_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = "https://test.example/odata"
    token = "private-test-value"
    pages = {
        "/$metadata": MODEL,
        "/": '{"value":[{"name":"Orders","url":"Orders"},{"name":"Lines","url":"Lines"}]}',
        "/Orders": json.dumps({"value": [ORDER], "@odata.nextLink": "?cursor=2"}),
        "/Orders?cursor=2": json.dumps({"value": [SECOND]}),
        "/Lines": json.dumps({"value": [LINE]}),
    }
    calls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer " + token
        assert request.url and request.url.startswith(root)
        path = request.url.removeprefix(root)
        calls.append(path)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = (
            "application/xml" if path == "/$metadata" else "application/json"
        )
        response._content = pages[path].encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    out = tmp_path / "live"
    plan = reconstruct(
        None, out, service_url=root, with_data=True, options=RequestOptions(token), max_requests=5
    )
    assert len(calls) == 5 and set(calls) == set(pages)
    assert plan["tables"]["Order"]["rows"] == 2
    assert not any(token.encode() in path.read_bytes() for path in out.iterdir())
    assert json.loads((out / "provenance.json").read_bytes())["target_dialect"] == "sqlserver"


def test_column_wide_fallback_and_cli(source: Path, tmp_path: Path) -> None:
    out = tmp_path / "fallback"
    changed = {
        **SECOND,
        "Stamp": "0001-01-01T00:00:00+01:00",
        "Cost": "0.123456789",
        "Code": "A",
        "Reading": "-0",
    }
    (tmp_path / "Orders.jsonl").write_text(json.dumps(ORDER) + "\n" + json.dumps(changed) + "\n")
    main(["reconstruct", str(source), "--rows", str(tmp_path), "--out", str(out)])
    mapping = json.loads((out / "mapping.json").read_bytes())
    cols = mapping["tables"]["Order"]["columns"]
    for name in ("Stamp", "Cost", "Code", "Reading"):
        assert cols[name]["type"].startswith("nvarchar")
        assert cols[name]["status"] == "fallback"
    values = [json.loads(line) for line in (out / "values.jsonl").read_bytes().splitlines()]
    assert {v["Cost"] for name, v in values if name == "Order"} == {ORDER["Cost"], changed["Cost"]}
    with pytest.raises(ValueError, match="accept-eula"):
        trial(out, accept_eula=False)


@pytest.mark.skipif(
    not os.getenv("ODATASQL_TEST_CONNECTION"), reason="requires disposable SQL Server database"
)
def test_complete_script_and_rollback(source: Path, tmp_path: Path) -> None:
    pyodbc = pytest.importorskip("pyodbc")
    connection = os.environ["ODATASQL_TEST_CONNECTION"]
    out = tmp_path / "full"
    schema = "odata_test_" + uuid.uuid4().hex
    reconstruct(source, out, schema=schema, rows=tmp_path)
    script = (out / "reconstruct.sql").read_text("utf8")
    with closing(pyodbc.connect(connection, autocommit=True)) as db:
        execute(db.cursor(), script)
        assert database(out, connection)["passed"]
        with pytest.raises(pyodbc.Error):
            execute(db.cursor(), script)
        assert database(out, connection)["passed"]
        invalid = tmp_path / "invalid"
        (tmp_path / "Lines.jsonl").write_text(json.dumps({**LINE, "Zone": 404}))
        reconstruct(source, invalid, schema=schema + "_invalid", rows=tmp_path)
        with pytest.raises(ValueError, match="load failed") as error:
            database(invalid, connection, load=True)
        assert connection not in str(error.value)
        assert db.execute("SELECT SCHEMA_ID(?)", schema + "_invalid").fetchval() is None


def test_recursive_sections_keep_the_parent_reference(tmp_path: Path) -> None:
    """Materialize the ancestor used by the self-referencing composite foreign key."""
    model = Path(__file__).resolve().parents[2] / "examples/recursive-outline/metadata.edmx"
    row = {
        "Code": "doc",
        "Locale": "en",
        "Sections": [{"Title": "A", "Children": [{"Title": "B", "Children": []}]}],
    }
    (tmp_path / "Outlines.jsonl").write_text(json.dumps(row), encoding="utf-8")
    out = tmp_path / "native"
    reconstruct(model, out, dialect="sqlserver", rows=tmp_path)
    records = (out / "values.jsonl").read_text(encoding="utf-8").splitlines()
    parent, child = [json.loads(line)[1] for line in records[1:]]
    assert parent["@ancestor"] is None
    assert child["@ancestor"] == parent["@node"] == "1"
    assert "FOREIGN KEY ([owner__Code], [owner__Locale], [@ancestor])" in (
        out / "constraints.sql"
    ).read_text(encoding="utf-8")
