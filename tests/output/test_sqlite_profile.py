"""Check portable SQLite reconstruction independently of the legacy SQLite workflow."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.engines.sqlite import register_text_comparison
from odatasql.reconstruct import reconstruct
from odatasql.sqlite.recipe import compile_recipe

MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema Namespace="Example" xmlns="http://docs.oasis-open.org/odata/ns/edm" xmlns:s="urn:example">
<EntityType Name="Item">
<Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int64" Nullable="false" s:StoreType="BIGINT"/>
<Property Name="Name" Type="Edm.String" MaxLength="18" s:StoreType="NCHAR(18)"/>
<Property Name="Label" Type="Edm.String"><Annotation Term="Example.StoreType" String="NVARCHAR(MAX)"/></Property>
<Property Name="Price" Type="Edm.Decimal" Precision="36" Scale="4" s:StoreType="DECIMAL(36,4)"/>
<Property Name="Stamp" Type="Edm.DateTimeOffset" Precision="9" s:StoreType="DATETIMEOFFSET(9)"/>
<Property Name="Enabled" Type="Edm.Boolean"/>
<Property Name="Bytes" Type="Edm.Binary" MaxLength="3"/>
<Property Name="Count" Type="Edm.Int16"/>
</EntityType>
<EntityContainer Name="Service"><EntitySet Name="Items" EntityType="Example.Item"/></EntityContainer>
</Schema></DataServices></Edmx>"""
ROW: dict = {
    "Id": "9223372036854775807",
    "Name": "  e\u0301 🌿   ",
    "Label": "",
    "Price": "98765432109876543210987654321.0100",
    "Stamp": "2024-10-18T04:03:02.000000009+05:30",
    "Enabled": True,
    "Bytes": "AP8",
    "Count": None,
}


@pytest.fixture
def model(tmp_path: Path) -> Path:
    path = tmp_path / "model.edmx"
    path.write_text(MODEL, encoding="utf8")
    return path


def test_portable_schema(model: Path, tmp_path: Path) -> None:
    out = tmp_path / "snapshot"
    result = reconstruct(model, out, dialect="sqlite", engine="sqlserver")
    sql = (out / "schema.sql").read_bytes()
    assert hashlib.sha256(sql).hexdigest() == result["schema_sql_sha256"]
    profile = result["provenance"]["sqlite_profile"]
    fields = profile["columns"]["Item"]
    assert fields["Count"]["source_store"] == {
        "status": "inferred",
        "types": ["smallint"],
        "basis": "Selected engine and EDM domain, unverified",
    }
    assert fields["Price"]["source_store"]["types"] == ["DECIMAL(36,4)"]
    assert fields["Price"]["affinity"] == "TEXT"
    assert fields["Name"]["source_constraints"]["MaxLength"] == "18"
    assert fields["Name"]["target_constraints"]["storage"] == "typeof"
    assert json.loads((out / "provenance.json").read_bytes()) == result["provenance"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql.decode())
        types = {r[1]: r[2] for r in db.execute("PRAGMA table_info(Item)")}
        assert types == {k: field["declared_type"] for k, field in fields.items()}
        assert types["Name"] == "NCHAR(18)" and types["Label"] == "NVARCHAR(MAX)"
        assert types["Stamp"] == types["Price"] == "TEXT"
        assert db.execute(
            "SELECT value FROM __odatasql_provenance WHERE name='source_engine'"
        ).fetchone() == ("sqlserver",)
        for col, value in [
            ("Enabled", 2),
            ("Name", "a" * 19),
            ("Price", "1.00001"),
            ("Bytes", b"1234"),
            ("Bytes", "abc"),
            ("Count", 32768),
            ("Count", 1.5),
            ("Name", b"abc"),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT INTO Item(Id,{col}) VALUES (1,?)", (value,))


@pytest.mark.parametrize("canonical", [False, True])
def test_transfer_without_value_loss(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, canonical: bool
) -> None:
    if canonical:
        model.write_text(
            MODEL.replace(
                '<PropertyRef Name="Id"/>', '<PropertyRef Name="Stamp"/><PropertyRef Name="Price"/>'
            )
            .replace('Name="Stamp" Type', 'Name="Stamp" Nullable="false" Type')
            .replace('Name="Price" Type', 'Name="Price" Nullable="false" Type')
        )

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.url == "https://service.example/Items"
        reply = requests.Response()
        reply.status_code = 200
        reply._content = json.dumps({"value": [ROW]}).encode()
        return reply

    monkeypatch.setattr(requests.Session, "send", send)
    out = tmp_path / "out"
    result = reconstruct(
        model,
        out,
        service_url="https://service.example/",
        dialect="sqlite",
        with_data=True,
        delay=0,
    )
    with closing(sqlite3.connect(out / "data.sqlite")) as db:
        assert db.execute("SELECT Id,Name,Label,Enabled,Bytes,Count FROM Item").fetchone() == (
            int(ROW["Id"]),
            ROW["Name"],
            "",
            1,
            b"\x00\xff",
            None,
        )
        if canonical:
            assert db.execute("SELECT Stamp,Price FROM Item").fetchone() == (
                "2024-10-17T22:33:02.000000009Z",
                ROW["Price"][:-2],
            )
            table = result["provenance"]["sqlite_profile"]["original_values"]["Item"]["table"]
            assert db.execute(f'SELECT source_Stamp, source_Price FROM "{table}"').fetchone() == (
                ROW["Stamp"],
                ROW["Price"],
            )
        else:
            assert db.execute("SELECT Stamp,Price FROM Item").fetchone() == (
                ROW["Stamp"],
                ROW["Price"],
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    for path in out.glob("*.json"):
        assert ROW["Stamp"] not in path.read_text(encoding="utf8")


def test_collisions_and_hostile_declarations(model: Path, tmp_path: Path) -> None:
    model.write_text(
        MODEL.replace("Item", "__odatasql_columns").replace("NCHAR(18)", "TEXT'); DROP TABLE x; --")
    )
    result = reconstruct(model, tmp_path / "out", dialect="sqlite")
    profile = result["provenance"]["sqlite_profile"]
    assert profile["metadata_tables"]["columns"] == "___odatasql_columns"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((tmp_path / "out/schema.sql").read_bytes().decode())
        assert db.execute(
            "SELECT declared_type FROM ___odatasql_columns WHERE column_name='Name'"
        ).fetchone() == ("TEXT",)
        db.execute("SELECT Name FROM __odatasql_columns")


def test_optional_unicode_collation() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        register_text_comparison(db, ignore_accents=True, ignore_padding=True)
        assert db.execute("SELECT 'Café ' = 'CAFE' COLLATE ODATA_UNICODE").fetchone() == (1,)
        assert db.execute("SELECT 'Café ' = 'CAFE'").fetchone() == (0,)


@pytest.mark.parametrize(
    "example", ["catalog-v3", "catalog-v4", "message-severity", "recursive-outline"]
)
def test_legacy_and_profile_examples(example: str, tmp_path: Path) -> None:
    folder = Path(__file__).resolve().parents[2] / "examples" / example
    refs = (
        (("Severity.xml", str(folder / "Severity.xml")),) if example == "message-severity" else ()
    )
    metadata = folder / "metadata.edmx"
    legacy = compile_recipe(metadata, tmp_path / "legacy", references_from_files=refs)
    current = reconstruct(metadata, tmp_path / "snapshot", references=refs, dialect="sqlite")
    assert "sqlite_profile" not in legacy["provenance"]
    assert legacy["summary"]["sqlite_tables"] + 3 == current["summary"]["sqlite_tables"]
    for name in ("legacy", "snapshot"):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript((tmp_path / name / "schema.sql").read_bytes().decode())
            db.executescript((folder / "rows.sql").read_text(encoding="utf8"))
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            if refs and name == "snapshot":
                assert db.execute(
                    "SELECT value FROM __odatasql_provenance WHERE name='input_sha256.references.0'"
                ).fetchone() == (
                    hashlib.sha256((folder / "Severity.xml").read_bytes()).hexdigest(),
                )
