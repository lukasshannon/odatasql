"""Offline Oracle recipes and optional checks on a disposable Oracle Free PDB."""

import base64
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from odatasql.engines.native.operations import database
from odatasql.engines.oracle.database import decode, settings
from odatasql.engines.oracle.profile import quote
from odatasql.engines.oracle.values import literal, raw, varchar
from odatasql.provenance.behavior import TESTS, replay
from odatasql.reconstruct import reconstruct

MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema Namespace="Forest" xmlns="http://docs.oasis-open.org/odata/ns/edm"
 xmlns:d="urn:sample" d:DatabaseEngine="Oracle"
 xmlns:g="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
<EntityType Name="Tree"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int64" Nullable="false" g:StoreGeneratedPattern="Identity"/>
<Property Name="ParentId" Type="Edm.Int64"/>
<Property Name="Mass" Type="Edm.Decimal" Precision="38" Scale="6"/>
<Property Name="Signed" Type="Edm.Decimal" Precision="7" Scale="2"/>
<Property Name="Measured" Type="Edm.DateTimeOffset" Precision="9"/>
<Property Name="Exact" Type="Edm.DateTimeOffset" Precision="10"/>
<Property Name="Title" Type="Edm.String" MaxLength="30"/>
<Property Name="Notes" Type="Edm.String"/>
<Property Name="Image" Type="Edm.Binary"/>
<NavigationProperty Name="Parent" Type="Forest.Tree">
<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>
</NavigationProperty></EntityType>
<EntityContainer Name="Park"><EntitySet Name="Trees" EntityType="Forest.Tree"/></EntityContainer>
</Schema></DataServices></Edmx>"""
ROW: dict = {
    "Id": 12,
    "ParentId": 14,
    "Mass": "98765432101234567890123456789012.987650",
    "Signed": "-0.00",
    "Measured": "2025-02-01T00:04:00.123456789+05:30",
    "Exact": "2001-01-01T23:59:59.1200000001Z",
    "Title": "",
    "Notes": "hidden\x00';\n/\n&bad" + " \U0001f331" * 2500,
    "Image": base64.urlsafe_b64encode(bytes(range(256)) * 20).decode().rstrip("="),
}
DSN = os.environ.get("ODATASQL_TEST_ORACLE", "")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Build a cyclic pair with distinct null, empty and escaped values."""
    path = tmp_path / "metadata.edmx"
    path.write_text(MODEL, encoding="utf8")
    empty = dict.fromkeys(ROW)
    rows = [
        ROW,
        {**empty, "Id": 14, "ParentId": 12, "Title": "\x01", "Notes": "", "Image": ""},
        {**empty, "Id": 15},
    ]
    (tmp_path / "Trees.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return path


def test_recipe(source: Path, tmp_path: Path) -> None:
    """Generate the same SQL with detection and an explicit target, without a driver."""
    out = tmp_path / "snapshot"
    plan = reconstruct(source, out, rows=tmp_path)
    assert plan["dialect"] == "oracle"
    cols = next(iter(plan["tables"].values()))["columns"]
    assert cols["Mass"]["type"] == "NUMBER(38,6)"
    assert cols["Measured"]["type"] == "TIMESTAMP(9) WITH TIME ZONE"
    assert cols["Signed"]["type"] == cols["Exact"]["type"] == "CLOB"
    assert cols["Title"]["empty_encoding"]
    sql = (out / "reconstruct.sql").read_text("utf8")
    assert "DEFERRABLE INITIALLY DEFERRED" in sql
    assert "START WITH LIMIT VALUE" in sql
    assert "DBMS_LOB.WRITEAPPEND" in sql and "hidden" not in sql
    assert "TO_TIMESTAMP_TZ" in sql and ROW["Mass"] in sql
    other = tmp_path / "other"
    reconstruct(source, other, dialect="oracle", rows=tmp_path)
    assert (out / "reconstruct.sql").read_bytes() == (other / "reconstruct.sql").read_bytes()
    (out / "data.sql").write_bytes(b"")
    with pytest.raises(ValueError, match="differs"):
        database(out, "", load=True)


def test_scalars() -> None:
    """Empty indexed values cannot collapse into SQL NULL."""
    for value in ("", "\x01", "\x01a", "a "):
        assert varchar(value) and decode(varchar(value), {"type": "VARCHAR2(5 CHAR)"}) == value
    for data in (b"", b"\0", b"\0a", b"a"):
        assert raw(data) and decode(raw(data), {"type": "RAW(2000)"}) == data.hex()
    with pytest.raises(ValueError, match="RAW"):
        literal({"type": "RAW(2000)"}, "00" * 2000)
    for name in ('bad"', "ROWID", "x\n", "y" * 129):
        with pytest.raises(ValueError):
            quote(name)


def test_transport() -> None:
    """Fail closed for remote cleartext and never echo credentials."""
    with pytest.raises(ValueError) as error:
        settings("oracle://user:secret@db.example/service")
    assert "secret" not in str(error.value)
    config = settings("oracle+tcps://user:a%40b@db.example/service")
    assert config["ssl_server_dn_match"] and config["password"] == "a@b"


@pytest.fixture
def owner() -> str:
    """Create an isolated owner only on an explicitly configured disposable instance."""
    if not DSN:
        pytest.skip("requires a disposable Oracle Free instance")
    client = pytest.importorskip("oracledb")
    name = "OT" + uuid.uuid4().hex.upper()
    password = "Ax7" + uuid.uuid4().hex[:20]
    with client.connect(**settings(DSN)) as db, db.cursor() as cur:
        cur.execute(f'CREATE USER {name} IDENTIFIED BY "{password}" QUOTA 50M ON SYSTEM')
        cur.execute(f"GRANT CREATE SESSION, CREATE TABLE, CREATE SEQUENCE TO {name}")
    return DSN.split("://")[0] + f"://{name}:{password}@" + DSN.rsplit("@", 1)[1]


def test_roundtrip(source: Path, tmp_path: Path, owner: str) -> None:
    """Verify all cells, replay comparison probes, then detect drift without overwriting."""
    client = pytest.importorskip("oracledb")
    out = tmp_path / "out"
    plan = reconstruct(source, out, schema=str(urlsplit(owner).username), rows=tmp_path)
    table = next(iter(plan["tables"]))
    assert database(out, owner, load=True)["passed"]
    assert database(out, owner)["passed"]
    with client.connect(**settings(owner)) as db, db.cursor() as cur:
        evidence = {
            "probes": [{"id": k, "outcome": "observed", "result": True} for k in TESTS],
            "nulls_first": False,
        }
        results = replay(cur, evidence, oracle=True)
        assert len(results) == len(TESTS) + 1
        cur.execute(
            f"""UPDATE {quote(table)} SET "Mass"=2, "Measured"=("Measured" AT TIME ZONE 'UTC') WHERE "Id"=12"""
        )
        db.commit()
        report = database(out, owner, load=True)
        assert not report["passed"] and report["operation"] == "verify"
        assert report["tables"][table]["mismatch_kinds"]["Measured"] == {"offset": 1}
        assert "hidden" not in json.dumps(report)
        cur.execute(f'INSERT INTO {quote(table)} ("Title") VALUES (NULL)')
        assert cur.execute(f'SELECT MAX("Id") FROM {quote(table)}').fetchone()[0] == 16
        db.rollback()
        cur.execute(f"ALTER TABLE {quote(table)} ADD extra NUMBER")
        assert database(out, owner)["structure"]


def test_invalid_reference(source: Path, tmp_path: Path, owner: str) -> None:
    """DDL survives, but failed deferred references roll back every row."""
    client = pytest.importorskip("oracledb")
    (tmp_path / "Trees.jsonl").write_text(json.dumps(ROW))
    out = tmp_path / "out"
    plan = reconstruct(source, out, schema=str(urlsplit(owner).username), rows=tmp_path)
    with pytest.raises(ValueError, match="constraint validation"):
        database(out, owner, load=True)
    with client.connect(**settings(owner)) as db, db.cursor() as cur:
        table = next(iter(plan["tables"]))
        assert cur.execute(f"SELECT COUNT(*) FROM {quote(table)}").fetchone()[0] == 0
