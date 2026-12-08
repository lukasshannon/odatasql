"""Exercise CSDL binary defaults through real SQLite inserts and referential actions."""

import sqlite3
from array import array
from contextlib import closing

import pytest

from odatasql.edm import Binary, Stream
from odatasql.schema.namespaces import LEGACY, MODERN
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def schema(declarations: str, edm: str = MODERN + "edm") -> str:
    envelope = MODERN + "edmx" if edm == MODERN + "edm" else LEGACY + "2007/06/edmx"
    model = Model(
        f"""<Edmx xmlns="{envelope}"><DataServices><Schema xmlns="{edm}" Namespace="Catalog">
        {declarations}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())[0]


def simple_schema(
    default: str, *, edm: str = MODERN + "edm", facets: str = "", kind: str = "Edm.Binary"
) -> str:
    return schema(
        f"""<EntityType Name="Record"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Data" Type="{kind}" DefaultValue="{default}" {facets}/>
        </EntityType>""",
        edm,
    )


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("", b""),
        ("AA", b"\0"),
        ("AA==", b"\0"),
        ("-_8", b"\xfb\xff"),
        ("-_8=", b"\xfb\xff"),
        ("_-7d", b"\xff\xee\xdd"),
    ],
)
def test_omission_stores_decoded_bytes_and_explicit_null_stays_null(
    text: str, value: bytes
) -> None:
    assert Binary.from_base64url(text) == value
    assert Binary.to_base64url(value) == text.rstrip("=")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(simple_schema(text))
        db.execute("INSERT INTO Record(Id) VALUES (1)")
        db.execute("INSERT INTO Record VALUES (2,NULL)")
        assert db.execute("SELECT typeof(Data),Data FROM Record ORDER BY Id").fetchall() == [
            ("blob", value),
            ("null", None),
        ]


@pytest.mark.parametrize(
    "text", ["A", "AA=", "A===", "AA===", "AA==AA==", "AA A", "ÅA", "+/8=", "AB", "AAF="]
)
def test_malformed_alphabet_padding_or_unused_bits_fail_compilation(text: str) -> None:
    with pytest.raises(ValueError, match="Data: invalid Edm.Binary DefaultValue"):
        simple_schema(text)


def test_binary_codec_round_trips_decoded_octets() -> None:
    data = bytes(range(256))
    for length in range(len(data) + 1):
        assert (
            Binary.from_base64url(Binary.to_base64url(memoryview(data)[:length])) == data[:length]
        )


@pytest.mark.parametrize("codec", [Binary, Stream])
def test_blob_readback_preserves_bytes_and_rejects_other_storage_classes(
    codec: type[Binary],
) -> None:
    """Check SQLite runtime types and mutable buffers at the codec boundary."""
    with closing(sqlite3.connect(":memory:")) as db:
        blob, text, number, real = db.execute("SELECT x'00ff', 'AP8=', 2, 2.5").fetchone()
    assert codec.from_sql(blob) == b"\x00\xff"
    buffer = bytearray(blob)
    decoded = codec.from_sql(memoryview(buffer))
    buffer.clear()
    assert isinstance(decoded, bytes) and decoded == blob
    for invalid in (text, number, real):
        with pytest.raises(TypeError, match="Expected binary content"):
            codec.from_sql(invalid)


@pytest.mark.parametrize("codec", [Binary, Stream])
def test_buffer_exporters_store_their_actual_octets(codec: type[Binary]) -> None:
    """Preserve mutable buffers, strided views and byte subclasses across a SQLite bind."""

    class CustomBytes(bytes):
        def __bytes__(self) -> bytes:
            return b"display representation"

    source = array("B", [0, 127, 255])
    snapshot = codec.to_sql(source)
    source[0] = 42
    with closing(sqlite3.connect(":memory:")) as db:
        row = db.execute(
            "SELECT ?, ?, ?",
            (snapshot, codec.to_sql(memoryview(source)[::2]), codec.to_sql(CustomBytes(b"raw"))),
        ).fetchone()
    assert row == (bytes([0, 127, 255]), bytes([42, 255]), b"raw")


def test_hexadecimal_legacy_defaults_follow_the_declaring_namespace() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(simple_schema("0Xabc", edm=LEGACY + "2009/11/edm"))
        db.execute("INSERT INTO Record(Id) VALUES (1)")
        assert db.execute("SELECT Data FROM Record").fetchone() == (bytes.fromhex("0abc"),)
    with pytest.raises(ValueError, match="legacy CSDL"):
        simple_schema("-_8=", edm=LEGACY + "2009/11/edm")


def test_v2_json_bytes_match_the_metadata_default_in_sqlite() -> None:
    ddl = simple_schema("0xfbff", edm=LEGACY + "2008/09/edm")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Record(Id) VALUES (1)")
        db.execute("INSERT INTO Record VALUES (2,?)", (Binary.from_base64("+/8="),))
        assert db.execute("SELECT count(DISTINCT Data) FROM Record").fetchone() == (1,)
        for (value,) in db.execute("SELECT Data FROM Record"):
            assert Binary.to_base64(value) == "+/8="
    assert Binary.from_base64("") == b""
    assert Binary.to_base64(memoryview(b"")) == ""


@pytest.mark.parametrize("text", ["-_8=", "+/8", "+/9=", "AA===", "AA A", "ÅA"])
def test_standard_base64_rejects_incorrect_alphabet_padding_or_unused_bits(text: str) -> None:
    with pytest.raises(ValueError, match="Base64"):
        Binary.from_base64(text)


@pytest.mark.parametrize(
    ("namespace", "codec"),
    [
        (LEGACY + "2008/09/edm", "from_base64"),
        (LEGACY + "2009/11/edm", "from_base64"),
        (MODERN + "edm", "from_base64url"),
    ],
)
def test_mapping_identifies_binary_json_decoder(namespace: str, codec: str) -> None:
    modern = namespace == MODERN + "edm"
    envelope = MODERN + "edmx" if modern else LEGACY + "2007/06/edmx"
    definition = '<TypeDefinition Name="Bytes" UnderlyingType="Edm.Binary"/>' if modern else ""
    typ = "Demo.Bytes" if modern else "Edm.Binary"
    model = Model(
        f"""<Edmx xmlns="{envelope}"><DataServices><Schema xmlns="{namespace}" Namespace="Demo">
        {definition}<EntityType Name="File"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Contents" Type="{typ}"/></EntityType></Schema></DataServices></Edmx>"""
    )
    _, mapping = compile_model(model, model.relationships())
    field = mapping["entities"]["Demo.File"]["properties"]["Contents"]
    assert field["sqlite_type"] == "BLOB"
    assert f"Binary.{codec}()" in " ".join(field["notes"])


def test_mapped_binary_type_and_set_default_foreign_key() -> None:
    ddl = schema("""<TypeDefinition Name="Code" UnderlyingType="Edm.Binary" MaxLength="2"/>
        <EntityType Name="Label"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Code" Type="Catalog.Code" Nullable="false"/>
          <NavigationProperty Name="Records" Type="Collection(Catalog.Record)" Partner="Label">
            <OnDelete Action="SetDefault"/>
          </NavigationProperty>
        </EntityType>
        <EntityType Name="Record"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="LabelId" Type="Edm.Int32" DefaultValue="1" Nullable="false"/>
          <Property Name="Code" Type="Catalog.Code" DefaultValue="AP8" Nullable="false"/>
          <NavigationProperty Name="Label" Type="Catalog.Label" Partner="Records" Nullable="false">
            <ReferentialConstraint Property="LabelId" ReferencedProperty="Id"/>
            <ReferentialConstraint Property="Code" ReferencedProperty="Code"/>
          </NavigationProperty>
        </EntityType>""")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.executemany("INSERT INTO Label VALUES (?,?)", [(1, b"\0\xff"), (2, b"A")])
        db.execute("INSERT INTO Record VALUES (1,2,?)", (b"A",))
        db.execute("DELETE FROM Label WHERE Id=2")
        assert db.execute("SELECT LabelId,Code FROM Record").fetchone() == (1, b"\0\xff")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("kind", "facets", "value", "edm"),
    [
        ("Edm.Binary", 'MaxLength="1"', "AP8", MODERN + "edm"),
        ("Edm.Binary", 'FixedLength="true" MaxLength="2"', "0x00", LEGACY + "2009/11/edm"),
        ("Edm.String", 'MaxLength="2"', "long", MODERN + "edm"),
        ("Edm.Decimal", 'Precision="3" Scale="0"', "1234", MODERN + "edm"),
    ],
)
def test_default_must_satisfy_the_generated_column_constraints(
    kind: str, facets: str, value: str, edm: str
) -> None:
    with pytest.raises(ValueError, match=r"Record\.Data: DefaultValue violates"):
        simple_schema(value, facets=facets, kind=kind, edm=edm)
