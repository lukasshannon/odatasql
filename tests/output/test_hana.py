"""HANA recipes and opt-in verification against a disposable database."""

import base64
import json
import os
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.engines.hana.database import settings
from odatasql.engines.hana.profile import quote
from odatasql.engines.hana.values import cesu8, literal
from odatasql.engines.native.operations import database, trial
from odatasql.provenance.behavior import TESTS, replay
from odatasql.reconstruct import reconstruct

MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema Namespace="Gallery" xmlns="http://docs.oasis-open.org/odata/ns/edm"
 xmlns:d="urn:example" d:DatabaseEngine="SAP HANA"
 xmlns:g="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
<EntityType Name="Print"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false" g:StoreGeneratedPattern="Identity"/>
<Property Name="Other" Type="Edm.Int32"/>
<Property Name="Amount" Type="Edm.Decimal" Precision="38" Scale="5"/>
<Property Name="Large" Type="Edm.Decimal" Precision="40" Scale="1"/>
<Property Name="Signed" Type="Edm.Decimal" Precision="5" Scale="2"/>
<Property Name="Made" Type="Edm.DateTimeOffset" Precision="7"/>
<Property Name="Exact" Type="Edm.DateTimeOffset" Precision="9"/>
<Property Name="Notes" Type="Edm.String"/>
<Property Name="Image" Type="Edm.Binary"/>
<NavigationProperty Name="Pair" Type="Gallery.Print">
<ReferentialConstraint Property="Other" ReferencedProperty="Id"/>
</NavigationProperty></EntityType>
<EntityContainer Name="Main"><EntitySet Name="Prints" EntityType="Gallery.Print"/></EntityContainer>
</Schema></DataServices></Edmx>"""

ROW: dict = {
    "Id": 4,
    "Other": 5,
    "Amount": "123456789012345678901234567890123.98765",
    "Large": "9" * 39 + ".1",
    "Signed": "-0.00",
    "Made": "2026-01-01T00:01:01.1234567-03:30",
    "Exact": "2025-02-02T12:00:00.987654321Z",
    "Notes": "private'\n;\0" + "\U0001f308" * 3000,
    "Image": base64.urlsafe_b64encode(bytes(range(256)) * 21).decode(),
}
DSN = os.environ.get("ODATASQL_TEST_HANA", "")
live = pytest.mark.skipif(not DSN, reason="requires a disposable HANA database")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """Supply a cyclic relationship and null, empty and large binary and text values."""
    path = tmp_path / "metadata.edmx"
    path.write_text(MODEL, encoding="utf8")
    empty = dict.fromkeys(ROW)
    rows = [ROW, {**empty, "Id": 5, "Other": 4, "Notes": "", "Image": ""}, {**empty, "Id": 6}]
    (tmp_path / "Prints.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return path


def test_recipe(source: Path, tmp_path: Path) -> None:
    """Automatic and explicit selection must produce identical standalone scripts."""
    out = tmp_path / "out"
    plan = reconstruct(source, out, rows=tmp_path)
    assert plan["dialect"] == "hana"
    cols = plan["tables"]["Print"]["columns"]
    assert cols["Amount"]["type"] == "DECIMAL(38,5)"
    assert cols["Made"]["type"] == "TIMESTAMP" and cols["Made"]["offset_column"]
    assert all(cols[k]["type"] == "NCLOB" for k in ("Large", "Signed", "Exact"))
    script = (out / "reconstruct.sql").read_text("utf8")
    assert (
        script.index("CREATE COLUMN TABLE")
        < script.index("INSERT INTO")
        < script.index("ADD FOREIGN KEY")
    )
    assert "private" not in script and ROW["Amount"] in script
    assert "FF7" in script and "BY DEFAULT AS IDENTITY" in script
    second = tmp_path / "explicit"
    reconstruct(source, second, rows=tmp_path, dialect="hana")
    assert (second / "reconstruct.sql").read_bytes() == (out / "reconstruct.sql").read_bytes()
    with pytest.raises(ValueError, match="licensed"):
        trial(out)
    (out / "data.sql").write_bytes(b"")
    with pytest.raises(ValueError, match="differs"):
        database(out, "", load=True)


def test_observed_overflow(source: Path, tmp_path: Path) -> None:
    """Use one fallback for the complete column when a later value needs more digits."""
    path = tmp_path / "Prints.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[1].update(Amount="0.000001", Made="2020-01-01T00:00:00.12345678Z")
    path.write_text("\n".join(map(json.dumps, rows)))
    plan = reconstruct(source, tmp_path / "out", rows=tmp_path)
    cols = plan["tables"]["Print"]["columns"]
    for key in ("Amount", "Made"):
        assert cols[key]["type"] == "NCLOB" and cols[key]["status"] == "fallback"
    assert "offset_column" not in cols["Made"]


def test_domains() -> None:
    """Prevent truncation, identifier injection and accidental cleartext connections."""
    assert cesu8("\U0001f600").hex() == "eda0bdedb880"
    assert quote('x"y') == '"x""y"'
    for invalid in ("a\nb", "a" * 128):
        with pytest.raises(ValueError):
            quote(invalid)
    with pytest.raises(ValueError, match="width"):
        literal({"type": "NVARCHAR(1)"}, "\U0001f600")
    with pytest.raises(ValueError) as failure:
        settings("hana://user:secret@remote.example:39041")
    assert "secret" not in str(failure.value)
    cfg = settings("hana+tls://user:a%40b@remote.example:443")
    assert cfg["encrypt"] and cfg["sslValidateCertificate"] and cfg["password"] == "a@b"


@live
def test_roundtrip(source: Path, tmp_path: Path) -> None:
    """Read back every cell, exercise probe SQL and detect offset and schema drift."""
    client = pytest.importorskip("hdbcli.dbapi")
    schema = "TEST" + uuid.uuid4().hex.upper()
    out = tmp_path / "snapshot"
    plan = reconstruct(source, out, schema=schema, rows=tmp_path)
    assert database(out, DSN, load=True)["passed"]
    assert database(out, DSN)["passed"]
    table = f'{quote(schema)}."Print"'
    label = quote(plan["tables"]["Print"]["columns"]["Made"]["offset_column"])
    with closing(client.connect(**settings(DSN))) as db, closing(db.cursor()) as cur:
        cur.execute(f'INSERT INTO {table} ("Other") VALUES (NULL)')
        cur.execute(f'SELECT MAX("Id") FROM {table}')
        assert cur.fetchone()[0] == 7
        db.rollback()
        probes = [{"id": k, "result": True, "outcome": "observed"} for k in TESTS]
        assert (
            len(replay(cur, {"probes": probes, "nulls_first": False}, hana=True)) == len(TESTS) + 1
        )
        cur.execute(
            f"""UPDATE {table} SET "Made"=ADD_SECONDS("Made",12600), {label}='Z' WHERE "Id"=4"""
        )
        db.commit()
        report = database(out, DSN, load=True)
        assert report["operation"] == "verify" and not report["passed"]
        assert report["tables"]["Print"]["mismatch_kinds"]["Made"] == {"offset": 1}
        assert "private" not in json.dumps(report)
        cur.execute(f'ALTER TABLE {table} ADD ("Extra" INTEGER)')
        db.commit()
        assert database(out, DSN)["structure"]


@live
def test_rollback(source: Path, tmp_path: Path) -> None:
    """A broken reference must not publish a partially loaded schema."""
    client = pytest.importorskip("hdbcli.dbapi")
    schema = "TEST" + uuid.uuid4().hex.upper()
    (tmp_path / "Prints.jsonl").write_text(json.dumps(ROW))
    out = tmp_path / "snapshot"
    reconstruct(source, out, schema=schema, rows=tmp_path)
    with pytest.raises(ValueError, match="constraints.sql"):
        database(out, DSN, load=True)
    with closing(client.connect(**settings(DSN))) as db, closing(db.cursor()) as cur:
        cur.execute("SELECT SCHEMA_NAME FROM SYS.SCHEMAS WHERE SCHEMA_NAME=?", (schema,))
        assert cur.fetchone() is None
