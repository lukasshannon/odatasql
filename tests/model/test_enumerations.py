"""Check enum values across CSDL declarations, wire values and SQLite relations."""

import sqlite3
from contextlib import closing
from xml.etree import ElementTree as ET

import pytest

from odatasql.csdl import EnumType, Member, SimpleIdentifier
from odatasql.edm import Byte
from odatasql.schema.namespaces import MODERN
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

FLAGS = """<EnumType Name="Access" IsFlags="true" UnderlyingType="Edm.Byte">
    <Member Name="Read" Value="1"/><Member Name="View" Value="1"/>
    <Member Name="Write" Value="2"/><Member Name="Both" Value="3"/>
    <Member Name="Audit" Value="8"/></EnumType>"""


def declaration(xml: str, namespace: str = MODERN + "edm") -> EnumType:
    node = ET.fromstring(xml.replace("<EnumType ", f'<EnumType xmlns="{namespace}" ', 1))
    return EnumType.from_element(node)


def test_enum_sql_keys_foreign_keys_defaults_and_collection_members() -> None:
    model = Model(
        f"""<Edmx xmlns="{MODERN}edmx"><DataServices><Schema xmlns="{MODERN}edm" Namespace="Catalog" Alias="C">
      {FLAGS}
      <EntityType Name="Policy"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Catalog.Access" Nullable="false"/>
        <NavigationProperty Name="Uses" Type="Collection(Catalog.Use)" Partner="Policy">
          <OnDelete Action="SetDefault"/>
        </NavigationProperty>
      </EntityType>
      <EntityType Name="Use"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Access" Type="C.Access" DefaultValue="Read,Write"/>
        <Property Name="History" Type="Collection(C.Access)" Nullable="true"/>
        <NavigationProperty Name="Policy" Type="Catalog.Policy" Partner="Uses">
          <ReferentialConstraint Property="Access" ReferencedProperty="Id"/>
        </NavigationProperty>
      </EntityType>
    </Schema></DataServices></Edmx>"""
    )
    enum = model.enums["Catalog.Access"]
    sql, mapping = compile_model(model, model.relationships())
    contract = mapping["enumerations"]["Catalog.Access"]
    assert contract["underlying_type"] == "Edm.Byte" and contract["is_flags"]
    assert contract["members"] == {"Read": 1, "View": 1, "Write": 2, "Both": 3, "Audit": 8}
    assert {(c["table"], c["column"]) for c in contract["columns"]} == {
        ("Policy", "Id"),
        ("Use", "Access"),
        ("Use__History", "value"),
    }
    properties = mapping["entities"]["Catalog.Use"]["properties"]
    for field in (properties["Access"], mapping["collections"][0]["item_properties"]["value"]):
        assert field["type"] == "C.Access"
        assert field["enumeration"] == "Catalog.Access"
        assert field["underlying_type"] == "Edm.Byte"
        assert mapping["enumerations"][field["enumeration"]]["view"] == contract["view"]
    assert "enumeration" not in properties["Id"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            "INSERT INTO Policy VALUES (?)", [(enum.to_sql("View"),), (enum.to_sql("Both"),)]
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Policy VALUES (?)", (enum.to_sql("Read"),))
        db.execute("INSERT INTO Use(Id) VALUES (1)")
        assert db.execute("SELECT Access, typeof(Access) FROM Use").fetchone() == (3, "integer")
        db.execute("UPDATE Use SET Access=?", (enum.to_sql("Read"),))
        db.execute("DELETE FROM Policy WHERE Id=1")
        assert db.execute("SELECT Access FROM Use").fetchone() == (3,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Use SET Access=1")
        db.executemany(
            "INSERT INTO Use__History VALUES (1,?,?)", [(0, enum.to_sql("129")), (1, None)]
        )
        for invalid in (-1, 256, 1.25, "Missing"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Use__History SET value=?", (invalid,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_wire_aliases_combinations_and_unnamed_values_round_trip() -> None:
    enum = declaration(FLAGS)
    for text in ("Read,Write", "Write,View", "1,2", "Both", "Read%2CWrite", "%2b1%2c%2B2"):
        assert enum.to_sql(text) == 3
        assert enum.from_sql(3) == "Both"
    with pytest.raises(TypeError, match="SQLite integer"):
        enum.from_sql("1")  # type: ignore[arg-type]
    assert enum.from_sql(enum.to_sql("View")) == "Read"
    assert enum.from_sql(enum.to_sql("Audit,Read")) == "Read,Audit"
    assert enum.from_sql(enum.to_sql("4,Read")) == "5"
    for number in range(256):
        assert enum.to_sql(enum.from_sql(number)) == number
    for invalid in (
        "",
        "read",
        "1.0",
        "Read,",
        "1_0",
        "٢",
        "256",
        "%2B256",
        "%2D1",
        "Read%252CWrite",
        "Read%2C",
        "%2B%2B1",
        -1,
        True,
        1.0,
    ):
        with pytest.raises((ValueError, TypeError)):
            enum.to_sql(invalid)  # type: ignore[arg-type]  # Exercise runtime rejection of floats.


@pytest.mark.parametrize(
    "name,minimum,maximum",
    [
        ("Byte", 0, 255),
        ("SByte", -128, 127),
        ("Int16", -(2**15), 2**15 - 1),
        ("Int32", -(2**31), 2**31 - 1),
        ("Int64", -(2**63), 2**63 - 1),
    ],
)
def test_underlying_integer_limits_are_exact(name: str, minimum: int, maximum: int) -> None:
    members = f'<Member Name="Low" Value="{minimum}"/><Member Name="High" Value="{maximum}"/>'
    enum = declaration(f'<EnumType Name="Limits" UnderlyingType="Edm.{name}">{members}</EnumType>')
    for label, value in (("Low", minimum), ("High", maximum)):
        assert enum.to_sql(label) == enum.to_sql(str(value)) == value
        assert enum.from_sql(value) == label
    for value in (minimum - 1, maximum + 1):
        with pytest.raises(ValueError):
            enum.to_sql(str(value))


def test_overlapping_composite_flags_preserve_int64_precision_and_unnamed_bits() -> None:
    high = 1 << 62
    enum = declaration(f"""<EnumType Name="Access" UnderlyingType="Edm.Int64" IsFlags="true">
        <Member Name="ReadWrite" Value="3"/><Member Name="Alias" Value="3"/>
        <Member Name="WriteAudit" Value="{high + 2}"/></EnumType>""")
    combined = high + 3
    assert enum.to_sql("Alias,WriteAudit") == combined
    assert enum.from_sql(combined) == "ReadWrite,WriteAudit"
    assert enum.to_sql(enum.from_sql(combined)) == combined
    assert enum.from_sql(combined | 4) == str(combined | 4)
    assert enum.to_sql(str(combined | 4)) == combined | 4


def test_narrow_enum_uses_int64_numeric_literal_width_and_underlying_range() -> None:
    enum = declaration(FLAGS)
    assert enum.to_sql("%2B" + "1".zfill(19)) == 1
    with pytest.raises(ValueError):
        enum.to_sql("1".zfill(20))
    with pytest.raises(ValueError, match="Outside Byte range"):
        enum.to_sql("256".zfill(19))


def test_scoped_reference_retains_the_set_when_resetting_a_named_default() -> None:
    model = Model(
        f"""<Edmx xmlns="{MODERN}edmx"><DataServices><Schema xmlns="{MODERN}edm" Namespace="Test">
      {FLAGS}
      <EntityType Name="Policy"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Test.Access" Nullable="false"/>
        <NavigationProperty Name="Uses" Type="Collection(Test.Use)" Partner="Policy">
          <OnDelete Action="SetDefault"/>
        </NavigationProperty></EntityType>
      <EntityType Name="Use"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Kind" Type="Test.Access" DefaultValue="View,Write"/>
        <NavigationProperty Name="Policy" Type="Test.Policy" Partner="Uses">
          <ReferentialConstraint Property="Kind" ReferencedProperty="Id"/>
        </NavigationProperty></EntityType>
      <EntityContainer Name="Service">
        <EntitySet Name="Public" EntityType="Test.Policy"/><EntitySet Name="Private" EntityType="Test.Policy"/>
        <EntitySet Name="Uses" EntityType="Test.Use"/>
      </EntityContainer></Schema></DataServices></Edmx>"""
    )
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    scope = next(child for child, parent in relation["sql_columns"] if parent == "@set")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for origin in ("Test.Service/Public", "Test.Service/Private"):
            db.executemany('INSERT INTO Policy(Id,"@set") VALUES (?,?)', [(1, origin), (3, origin)])
        db.execute(f'INSERT INTO Use(Id,Kind,"{scope}") VALUES (1,1,?)', ("Test.Service/Private",))
        db.execute('DELETE FROM Policy WHERE Id=1 AND "@set"=?', ("Test.Service/Private",))
        assert db.execute(f'SELECT Kind,"{scope}" FROM Use').fetchone() == (
            3,
            "Test.Service/Private",
        )


def test_compile_rejects_a_misspelled_enum_default() -> None:
    model = Model(
        f"""<Edmx xmlns="{MODERN}edmx"><DataServices><Schema xmlns="{MODERN}edm" Namespace="Test">
      {FLAGS}<EntityType Name="Row"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Value" Type="Test.Access" DefaultValue="Read,Missing"/>
      </EntityType></Schema></DataServices></Edmx>"""
    )
    with pytest.raises(
        ValueError,
        match=r"Value: invalid Test\.Access DefaultValue: .*unknown enumeration value 'Missing'",
    ):
        compile_model(model, model.relationships())


def test_enumeration_members_follow_csdl_identifier_rules() -> None:
    name = "A\u200cB"
    enum = declaration(f'<EnumType Name="Kind"><Member Name="{name}"/></EnumType>')
    assert enum.from_sql(enum.to_sql(name)) == name
    with pytest.raises(ValueError, match="simple identifier"):
        declaration('<EnumType Name="Kind"><Member Name="℘"/></EnumType>')


def test_python_enum_codec_rejects_overflow_and_duplicate_member_names() -> None:
    enum = EnumType(SimpleIdentifier("Code"), underlying_type=Byte)
    first = Member(SimpleIdentifier("First"), 254)
    last = Member(SimpleIdentifier("Last"))
    enum.contents.extend([first, last])
    assert enum.to_sql("Last") == 255
    enum.contents.append(Member(SimpleIdentifier("Overflow")))
    with pytest.raises(ValueError, match="Code.Overflow: Outside Byte range"):
        enum.to_sql("Overflow")
    enum.contents[-1] = Member(first.name, 42)
    with pytest.raises(ValueError, match="Code: duplicate enumeration member First"):
        enum.from_sql(42)


def test_implicit_members_and_legacy_numbering() -> None:
    xml = '<EnumType Name="State"><Member Name="First"/><Member Name="Second"/><Member Name="Last"/></EnumType>'
    enum = declaration(xml)
    assert enum.member_values == {"First": 0, "Second": 1, "Last": 2}
    assert enum.underlying_type.edm_name == "Edm.Int32"
    assert enum.to_sql("-2147483648") == -(2**31)
    with pytest.raises(ValueError):
        enum.to_sql("First,Second")
    with pytest.raises(ValueError):
        enum.to_sql(str(2**31))
    legacy = declaration(
        xml.replace('Name="Second"', 'Name="Second" Value="4"'),
        "http://schemas.microsoft.com/ado/2009/11/edm",
    )
    assert legacy.member_values == {"First": 0, "Second": 4, "Last": 5}


@pytest.mark.parametrize(
    ("attrs", "members"),
    [
        ("", ""),
        ("", '<Member Name="A"/><Member Name="B" Value="1"/>'),
        ('IsFlags="true"', '<Member Name="A"/>'),
        ('IsFlags="true"', '<Member Name="A" Value="-1"/>'),
        ('IsFlags="sometimes"', '<Member Name="A"/>'),
        ("", '<Member Name="A"/><Member Name="A"/>'),
        ('UnderlyingType="Edm.Byte"', '<Member Name="A" Value="256"/>'),
        ('UnderlyingType="Edm.Double"', '<Member Name="A"/>'),
        ("", '<Member Name="A" Value="1_0"/>'),
    ],
)
def test_invalid_enum_declaration_fails(attrs: str, members: str) -> None:
    with pytest.raises(ValueError):
        declaration(f'<EnumType Name="Status" {attrs}>{members}</EnumType>')
