"""Exercise both InnoDB dialects offline and on optional disposable servers."""

import json
import os
import uuid
from pathlib import Path

import pytest

from odatasql.engines.mysql.database import execute_file, settings
from odatasql.engines.mysql.profile import quote
from odatasql.engines.native.operations import database
from odatasql.reconstruct import reconstruct

MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema Namespace="Demo" xmlns="http://docs.oasis-open.org/odata/ns/edm"
 xmlns:d="urn:sample" d:DatabaseEngine="DIALECT"
 xmlns:g="http://schemas.microsoft.com/ado/2009/02/edm/annotation">
<EntityType Name="Group"><Key><PropertyRef Name="Id"/><PropertyRef Name="Region"/></Key>
<Property Name="Id" Type="Edm.Int64" Nullable="false" g:StoreGeneratedPattern="Identity"/>
<Property Name="Region" Type="Edm.Int32" Nullable="false"/>
<Property Name="ParentId" Type="Edm.Int64"/>
<Property Name="Label" Type="Edm.String" MaxLength="64"/>
<Property Name="Cost" Type="Edm.Decimal" Precision="52" Scale="6"/>
<Property Name="Fine" Type="Edm.Decimal" Precision="40" Scale="35"/>
<Property Name="Signed" Type="Edm.Decimal" Precision="5" Scale="2"/>
<Property Name="Stamp" Type="Edm.DateTimeOffset" Precision="6"/>
<Property Name="Precise" Type="Edm.DateTimeOffset" Precision="9"/>
<Property Name="Day" Type="Edm.Date"/>
<Property Name="Clock" Type="Edm.TimeOfDay" Precision="5"/>
<Property Name="Bytes" Type="Edm.Binary" g:StoreGeneratedPattern="Computed"/>
<Property Name="Active" Type="Edm.Boolean"/>
<Property Name="Reading" Type="Edm.Single"/>
<Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/>
<NavigationProperty Name="Parent" Type="Demo.Group">
<ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>
<ReferentialConstraint Property="Region" ReferencedProperty="Region"/>
</NavigationProperty></EntityType>
<EntityContainer Name="Api"><EntitySet Name="Groups" EntityType="Demo.Group"/></EntityContainer>
</Schema></DataServices></Edmx>"""
ROW: dict = {
    "Id": 0,
    "Region": 1,
    "ParentId": "9007199254740993",
    "Label": " e\u0301 🌿\x00'; DROP TABLE x; --\n   ",
    "Cost": "123456789012345678901234567890123456789.987650",
    "Fine": "0." + "1" * 35,
    "Signed": "-0.00",
    "Stamp": "2025-02-01T00:04:00.123456+05:30",
    "Precise": "2001-01-01T23:59:59.120000001Z",
    "Clock": "10:20:30.12345",
    "Day": "2024-02-29",
    "Bytes": "AP8",
    "Active": True,
    "Reading": 0.1,
    "Tags": ["a", "A", "a "],
}
SECOND = {
    **ROW,
    "Id": ROW["ParentId"],
    "ParentId": 0,
    "Label": "",
    "Stamp": None,
    "Bytes": "",
    "Tags": [],
    "Active": False,
}


@pytest.fixture(params=["mysql", "mariadb"])
def dialect(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def source(tmp_path: Path, dialect: str) -> Path:
    model = tmp_path / "model.edmx"
    model.write_text(MODEL.replace("DIALECT", dialect), encoding="utf8")
    (tmp_path / "Groups.jsonl").write_text(json.dumps(ROW) + "\n" + json.dumps(SECOND))
    return model


@pytest.fixture
def uri(dialect: str) -> str:
    connection = os.environ.get("ODATASQL_TEST_" + dialect.upper())
    if not connection:
        pytest.skip("requires a dedicated disposable database server")
    return connection


def test_snapshot(source: Path, tmp_path: Path, dialect: str) -> None:
    out = tmp_path / "snapshot"
    result = reconstruct(source, out, rows=tmp_path)
    assert result["dialect"] == dialect
    fields = result["tables"]["Group"]["columns"]
    assert fields["Fine"]["type"] == ("decimal(40,35)" if dialect == "mariadb" else "longtext")
    assert fields["Signed"]["type"] == fields["Precise"]["type"] == "longtext"
    assert fields["Stamp"]["type"] == "datetime(6)"
    assert fields["Cost"]["type"] == "decimal(52,6)"
    script = (out / "reconstruct.sql").read_text(encoding="utf8")
    assert "NO_AUTO_VALUE_ON_ZERO" in script
    assert "DROP TABLE x" not in script
    assert (
        script.index("ADD FOREIGN KEY")
        < script.index("START TRANSACTION")
        < script.index("NOT EXISTS")
    )
    assert script.index("foreign_key_checks=0") < script.rindex("foreign_key_checks=1")
    for file in ("mapping.json", "schema.html", "provenance.json", "provenance.md"):
        assert ROW["Cost"] not in (out / file).read_text(encoding="utf8")
    other = tmp_path / "again"
    reconstruct(source, other, rows=tmp_path)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {
        p.name: p.read_bytes() for p in other.iterdir()
    }


def test_settings_and_escaping(source: Path, tmp_path: Path, dialect: str) -> None:
    assert quote("a\x60b") == "\x60a\x60\x60b\x60"
    with pytest.raises(ValueError, match="dedicated"):
        reconstruct(source, tmp_path / "bad", schema="sys")
    with pytest.raises(ValueError) as error:
        settings(f"{dialect}://user:private@localhost/db?local_infile=1", dialect)
    assert "private" not in str(error.value)
    assert settings(f"{dialect}://name:a%3Ab%40c@127.0.0.1", dialect)["password"] == "a:b@c"


def test_oversized_key_fails_closed(source: Path, tmp_path: Path) -> None:
    model = source.read_text().replace('Type="Edm.Int64"', 'Type="Edm.String"')
    source.write_text(model)
    (tmp_path / "Groups.jsonl").write_text(
        json.dumps({**ROW, "Id": "x" * 192, "ParentId": "x" * 192})
    )
    with pytest.raises(ValueError, match="key width"):
        reconstruct(source, tmp_path / "bad", rows=tmp_path)
    assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize("manual", [False, True])
def test_live_cycles_and_tampering(
    source: Path, tmp_path: Path, dialect: str, uri: str, manual: bool
) -> None:
    client = pytest.importorskip("pymysql")
    schema = "snapshot_" + uuid.uuid4().hex
    out = tmp_path / "snapshot"
    plan = reconstruct(source, out, schema=schema, rows=tmp_path)
    table = quote(schema) + "." + quote("Group")
    suffix = quote(plan["tables"]["Group"]["columns"]["Stamp"]["offset_column"])
    with client.connect(**settings(uri, dialect), autocommit=True) as db, db.cursor() as cur:
        if manual:
            execute_file(cur, out / "reconstruct.sql")
        result = database(out, uri, load=True)
        assert result["passed"], result
        assert result["operation"] == ("verify" if manual else "load")
        assert database(out, uri, load=True)["operation"] == "verify"
        cur.execute(f"SELECT Label,Bytes,Cost,{suffix} FROM {table} WHERE Id=0")
        row = cur.fetchone()
        assert row[0:2] == (ROW["Label"], b"\x00\xff")
        assert str(row[2]) == ROW["Cost"] and row[3] == "+05:30"
        with pytest.raises(client.IntegrityError):
            cur.execute(f"UPDATE {table} SET ParentId=99 WHERE Id=0")
        cur.execute(f"UPDATE {table} SET Cost=1,{suffix}='+03:30' WHERE Id=0")
        result = database(out, uri)
        assert not result["passed"]
        assert result["tables"]["Group"]["mismatches"] == {"Cost": 1, "Stamp": 1}
        assert result["tables"]["Group"]["mismatch_kinds"]["Stamp"] == {"offset": 1}
        assert ROW["Cost"] not in json.dumps(result)
        cur.execute(f"ALTER TABLE {table} ADD Other int")
        assert database(out, uri)["structure"]


def test_invalid_reference_rolls_back_rows(
    source: Path, tmp_path: Path, dialect: str, uri: str
) -> None:
    client = pytest.importorskip("pymysql")
    schema = "snapshot_" + uuid.uuid4().hex
    out = tmp_path / "snapshot"
    (tmp_path / "Groups.jsonl").write_text(json.dumps(ROW))
    reconstruct(source, out, schema=schema, rows=tmp_path)
    result = database(out, uri, load=True)
    assert not result["passed"] and any("unmatched" in x for x in result["structure"])
    with client.connect(**settings(uri, dialect)) as db, db.cursor() as cur:
        for table in ("Group", "Group__Tags"):
            cur.execute(f"SELECT count(*) FROM {quote(schema)}.{quote(table)}")
            assert cur.fetchone() == (0,)
