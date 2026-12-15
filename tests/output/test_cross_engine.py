"""Exercise the same inputs through every snapshot target and the legacy compiler."""

import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.engines.native.operations import database, trial
from odatasql.http import RequestOptions
from odatasql.reconstruct import reconstruct
from odatasql.sqlite.recipe import compile_recipe

NATIVE = ("sqlserver", "azure-sql", "postgresql", "mysql", "mariadb", "oracle", "hana")
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
# Generated with the tagged v1.2.1 compiler. Keep these independent of current code.
LEGACY = {
    "catalog-v3": "c4b3eb51f898ed73d052dfd9abf721c8b329f481d8f03207d8614eb84cabc16f",
    "catalog-v4": "95a27fee020eb55515cc5735a87da0347c9182e527c9d14fcfb9416fabe1d2ec",
    "message-severity": "1aa937251b57bcef47293b050473889b28867dbe2fddc9fc74c412d4f200ae7b",
    "recursive-outline": "7f82d84a4fadaee96b04105cb3573b451c13a14b8274c37ecfbf5e2b5c1a78d1",
}
MODEL = """<Edmx Version="4.0" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
<DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Studio"
 xmlns:x="urn:sample" x:DatabaseEngine="PostgreSQL">
<EntityType Name="Piece"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int64" Nullable="false"/>
<Property Name="Title" Type="Edm.String" MaxLength="64">
<Annotation Term="Studio.StoreType" String="NVARCHAR(64)"/></Property>
<Property Name="Amount" Type="Edm.Decimal" Precision="30" Scale="6"/>
<Property Name="Stamp" Type="Edm.DateTimeOffset" Precision="7"/>
<Property Name="Image" Type="Edm.Binary"/>
</EntityType>
<Annotations Target="Studio.Piece/Title"><Annotation Term="Studio.DbType"><String>TEXT</String></Annotation></Annotations>
<EntityContainer Name="Service"><EntitySet Name="Pieces" EntityType="Studio.Piece"/></EntityContainer>
</Schema></DataServices></Edmx>"""
ROWS: list[dict] = [
    {
        "Id": "9007199254740993",
        "Title": "private-row';\nGO\n-- \U0001f309  ",
        "Amount": "123456789012345678901234.560010",
        "Stamp": "2024-12-31T23:59:59.1234567-05:30",
        "Image": "AP8",
    },
    {"Id": "8", "Title": "", "Amount": "0.000001", "Stamp": None, "Image": ""},
    {"Id": "7", "Title": None, "Amount": None, "Stamp": None, "Image": None},
]


@pytest.fixture
def model(tmp_path: Path) -> Path:
    path = tmp_path / "model.edmx"
    path.write_text(MODEL, encoding="utf8")
    (tmp_path / "Pieces.jsonl").write_text("\n".join(map(json.dumps, ROWS)))
    return path


@pytest.mark.parametrize("name", LEGACY)
def test_legacy_sql(name: str, tmp_path: Path) -> None:
    example = EXAMPLES / name
    references = (
        (("Severity.xml", str(example / "Severity.xml")),) if name == "message-severity" else ()
    )
    legacy = tmp_path / "legacy"
    compile_recipe(example / "metadata.edmx", legacy, references_from_files=references)
    assert hashlib.sha256((legacy / "schema.sql").read_bytes()).hexdigest() == LEGACY[name]
    out = tmp_path / "snapshot"
    reconstruct(example / "metadata.edmx", out, dialect="sqlite", references=references)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text("utf8"))
        db.executescript((example / "rows.sql").read_text("utf8"))
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.parametrize("dialect", ("sqlite", *NATIVE))
def test_determinism_and_provenance(model: Path, tmp_path: Path, dialect: str) -> None:
    outputs = []
    for i in range(2):
        out = tmp_path / str(i)
        result = reconstruct(
            model, out, dialect=dialect, rows=None if dialect == "sqlite" else tmp_path
        )
        outputs.append({file.name: file.read_bytes() for file in out.iterdir()})
        assert result["provenance"]["target_dialect"] == dialect
        assert result["source"]["targets"]["Studio.Piece/Title"]
        if dialect != "sqlite":
            col = result["tables"]["Piece"]["columns"]["Title"]
            assert col["source_store"] == {
                "status": "conflicting",
                "types": ["NVARCHAR(64)", "TEXT"],
            }
            assert len(col["declarations"]) == 2
            assert "Source type (conflicting)" in (out / "schema.html").read_text("utf8")
            assert (
                result["sha256"]["reconstruct.sql"]
                == hashlib.sha256(outputs[-1]["reconstruct.sql"]).hexdigest()
            )
            (tmp_path / "Pieces.jsonl").write_text("\n".join(map(json.dumps, reversed(ROWS))))
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("dialect", NATIVE)
def test_catalog_declarations(tmp_path: Path, dialect: str) -> None:
    """Trace inheritance, a flattened leaf and a collection value to their XML owners."""
    plan = reconstruct(
        EXAMPLES / "catalog-v4" / "metadata.edmx", tmp_path / "recipe", dialect=dialect
    )
    for table, field, target in (
        ("Item", "Id", "Example.Record/Id"),
        ("Item", "Details__Label", "Example.Details/Label"),
        ("Item__Tags", "value", "Example.Item/Tags"),
    ):
        spec = plan["tables"][table]["columns"][field]
        assert spec["declarations"] == plan["source"]["targets"][target]
        assert target in spec["evidence"]


@pytest.mark.parametrize("dialect", NATIVE)
def test_untrusted_hint(model: Path, tmp_path: Path, dialect: str) -> None:
    """An arbitrary storage hint is evidence, never an executable type or HTML."""
    model.write_text(
        MODEL.replace("NVARCHAR(64)", "x); DROP TABLE Danger; &lt;script&gt;"), encoding="utf8"
    )
    out = tmp_path / "recipe"
    result = reconstruct(model, out, dialect=dialect)
    assert any(
        "Danger" in hint
        for hint in result["tables"]["Piece"]["columns"]["Title"]["source_store"]["types"]
    )
    assert b"Danger" not in (out / "reconstruct.sql").read_bytes()
    assert b"<script>" not in (out / "schema.html").read_bytes()


def test_automatic_target_is_not_an_override(model: Path, tmp_path: Path) -> None:
    report = reconstruct(model, tmp_path / "auto", rows=tmp_path)
    assert report["dialect"] == "postgresql"
    assert report["provenance"]["target_policy"] == "follow-source"
    assert report["provenance"]["overrides"] == {"engine": None, "dialect": None}


def test_bad_mapping(tmp_path: Path) -> None:
    for invalid in ("null", '{"dialect":"private-record"}', "not-json"):
        (tmp_path / "mapping.json").write_text(invalid)
        with pytest.raises(ValueError, match="mapping.json") as error:
            database(tmp_path, "private-auth")
        assert "private" not in str(error.value)


@pytest.mark.parametrize("dialect", NATIVE)
def test_tamper_before_connection(model: Path, tmp_path: Path, dialect: str) -> None:
    out = tmp_path / "result"
    reconstruct(model, out, dialect=dialect)
    for file in ("data.sql", "reconstruct.sql", "values.jsonl"):
        path = out / file
        original = path.read_bytes()
        path.write_bytes(original + b"changed")
        for operation in (lambda: database(out, "secret", load=True), lambda: trial(out)):
            with pytest.raises(ValueError, match="differs") as error:
                operation()
            assert "secret" not in str(error.value)
        path.write_bytes(original)


@pytest.mark.parametrize("dialect", ("auto", "sqlite", *NATIVE))
def test_service_privacy(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dialect: str
) -> None:
    if dialect == "auto":
        model.write_text(MODEL.replace('x:DatabaseEngine="PostgreSQL"', ""), encoding="utf8")
    root = "https://sample.example/odata/"
    calls = []

    def respond(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.method == "GET" and request.url == root + "Pieces"
        assert request.headers["Authorization"] == "Bearer private-auth"
        assert request.headers["X-Test"] == "private-header"
        calls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.headers["X-Database-Product"] = "PostgreSQL"
        response._content = json.dumps({"value": ROWS}).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", respond)
    out = tmp_path / "out"
    report = reconstruct(
        model,
        out,
        dialect=None if dialect == "auto" else dialect,
        service_url=root,
        options=RequestOptions("private-auth", headers={"X-Test": "private-header"}),
        with_data=True,
        delay=0,
        max_requests=1,
    )
    if dialect == "auto":
        provenance = report["provenance"]
        assert provenance["overrides"]["dialect"] is None
        assert provenance["target_policy"] == "initial-source"
        assert provenance["source_engine"]["name"] == "postgresql"
        assert provenance["target_dialect"] == "sqlite"
        dialect = "sqlite"
    assert len(calls) == 1
    for file in out.iterdir():
        data = file.read_bytes()
        assert b"private-auth" not in data and b"private-header" not in data
        if file.suffix in (".md", ".html", ".json"):
            assert b"private-row" not in data and ROWS[0]["Amount"].encode() not in data
    if dialect == "sqlite":
        with closing(sqlite3.connect(out / "data.sqlite")) as db:
            assert db.execute(
                'SELECT "Title","Amount","Stamp","Image" FROM "Piece" WHERE "Id"=?',
                (int(ROWS[0]["Id"]),),
            ).fetchone() == (ROWS[0]["Title"], ROWS[0]["Amount"], ROWS[0]["Stamp"], b"\0\xff")
    else:
        rows = [json.loads(line)[1] for line in (out / "values.jsonl").read_bytes().splitlines()]
        assert len(rows) == 3 and any(
            row["Title"] == ROWS[0]["Title"] and row["Amount"] == ROWS[0]["Amount"] for row in rows
        )


@pytest.mark.parametrize("dialect", NATIVE)
def test_container_matrix(model: Path, tmp_path: Path, dialect: str) -> None:
    """Run only explicitly selected local containers. Azure SQL uses SQL Server emulation."""
    hana = os.getenv("ODATASQL_TEST_HANA") if dialect == "hana" else None
    if dialect == "hana" and not hana:
        pytest.skip("requires a disposable HANA tenant")
    if not hana and dialect not in os.getenv("ODATASQL_TEST_CONTAINERS", "").split(","):
        pytest.skip("select local test containers explicitly")
    out = tmp_path / "snapshot"
    schema = "TEST" + uuid.uuid4().hex.upper() if hana else "odata"
    reconstruct(model, out, dialect=dialect, rows=tmp_path, schema=schema)
    result = (
        database(out, hana, load=True)
        if hana
        else trial(out, accept_eula=os.getenv("ODATASQL_ACCEPT_SQLSERVER_EULA") == "Y")
    )
    assert result["passed"] and result["tables"]["Piece"]["cells_checked"] == 15
    for file in ("verification.md", "verification.json"):
        assert b"private-row" not in (out / file).read_bytes()
