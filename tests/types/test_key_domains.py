"""Exercise CSDL key type and nullability rules through the SQLite compiler."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def metadata(
    kind: str,
    *,
    nested: bool,
    named: bool,
    nullable: str = ' Nullable="false"',
    version: str = "4.01",
) -> str:
    typedef = f'<TypeDefinition Name="Code" UnderlyingType="{kind}"/>' if named else ""
    key_type = "K.Code" if named else kind
    leaf = f'<Property Name="Code" Type="{key_type}"{nullable}/>'
    complex_type = f'<ComplexType Name="Address">{leaf}</ComplexType>' if nested else ""
    member = '<Property Name="Site" Type="K.Address" Nullable="false"/>' if nested else leaf
    path = "Site/Code" if nested else "Code"
    alias = ' Alias="SiteCode"' if nested else ""
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Keys" Alias="K">{typedef}{complex_type}
        <EntityType Name="Destination"><Key><PropertyRef Name="{path}"{alias}/></Key>{member}</EntityType>
        <EntityType Name="Visit"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="TargetCode" Type="{key_type}"/>
          <NavigationProperty Name="Target" Type="K.Destination">
            <ReferentialConstraint Property="TargetCode" ReferencedProperty="{path}"/>
          </NavigationProperty></EntityType>
      </Schema></DataServices></Edmx>"""


def compile_xml(xml: str | bytes) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        ("Boolean", 1),
        ("Byte", 255),
        ("SByte", -128),
        ("Int16", -32768),
        ("Int32", 2**31 - 1),
        ("Int64", -(2**63)),
        ("Date", "2000-02-29"),
        ("DateTimeOffset", "2000-02-29T00:00:00Z"),
        ("Decimal", "12345"),
        ("Duration", "PT60S"),
        ("Guid", "00000000-0000-0000-0000-000000000001"),
        ("String", "Port"),
        ("TimeOfDay", "23:59:59"),
    ],
)
def test_all_permitted_primitives_as_named_nested_keys(kind: str, stored: int | str) -> None:
    sql, report = compile_xml(metadata("Edm." + kind, nested=True, named=True))
    assert report["entities"]["Keys.Destination"]["properties"]["Site/Code"]["column"] == "SiteCode"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("PRAGMA table_info(Destination)").fetchone()[1] == "SiteCode"
        db.execute("INSERT INTO Destination VALUES (?)", (stored,))
        db.execute("INSERT INTO Visit VALUES (1,?)", (stored,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Destination VALUES (?)", (stored,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Destination")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_guid_keys_check_the_entire_value_on_inserts_and_reference_updates(encoding: str) -> None:
    sql, _ = compile_xml(metadata("Edm.Guid", nested=True, named=True))
    guid = "a1234567-89ab-cdef-0123-456789abcdef"
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(sql)
        db.execute("INSERT INTO Destination VALUES (?)", (guid,))
        db.execute("INSERT INTO Visit VALUES (1,?)", (guid,))
        for invalid in (
            guid + "\0",
            guid + "\0suffix",
            guid.upper(),
            guid.replace("-", ""),
            guid[:-1],
            guid + "0",
            guid[:-1] + "g",
            guid.replace("a1", "a-"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute("INSERT INTO Destination VALUES (?)", (invalid,))
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute("UPDATE Visit SET TargetCode=?", (invalid,))
        assert db.execute("SELECT TargetCode FROM Visit").fetchone() == (guid,)
        db.execute("UPDATE Visit SET TargetCode=NULL")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    "kind", ["Binary", "Single", "Double", "Stream", "GeometryPoint", "GeographyPolygon"]
)
@pytest.mark.parametrize(
    ("nested", "named", "version"), [(False, False, "4.0"), (True, True, "4.01")]
)
def test_invalid_types_identify_the_entity_and_component(
    kind: str, nested: bool, named: bool, version: str
) -> None:
    path = "Site/Code" if nested else "Code"
    typ = f"K.Code (underlying Edm.{kind})" if named else "Edm." + kind
    with pytest.raises(ValueError) as error:
        compile_xml(metadata("Edm." + kind, nested=nested, named=named, version=version))
    assert str(error.value) == f"Keys.Destination: {typ} is not an allowed key type for {path}"


@pytest.mark.parametrize("kind", ["Collection(Edm.Int32)", "K.Address", "Edm.PrimitiveType"])
def test_key_path_must_end_at_a_scalar_value(kind: str) -> None:
    xml = metadata("Edm.Int32", nested=True, named=False)
    xml = xml.replace('Name="Code" Type="Edm.Int32"', f'Name="Code" Type="{kind}"')
    with pytest.raises(ValueError, match="not an allowed key type for Site/Code"):
        compile_xml(xml)


@pytest.mark.parametrize("nullable", ["", ' Nullable="true"'])
@pytest.mark.parametrize("nested", [False, True])
def test_v4_keys_require_nonnullable_leaves_even_when_type_is_named(
    nullable: str, nested: bool
) -> None:
    path = "Site/Code" if nested else "Code"
    with pytest.raises(ValueError, match=f"Keys.Destination: nullable member in key path {path}"):
        compile_xml(metadata("Edm.Int32", nested=nested, named=True, nullable=nullable))
