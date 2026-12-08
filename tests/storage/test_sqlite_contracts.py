"""Test storage contracts against SQLite itself using small, synthetic models."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def model_with(declarations: str) -> Model:
    return Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop" Alias="S">
        {declarations}</Schema></DataServices></Edmx>""")


def database(model: Model, index: dict | None = None) -> sqlite3.Connection:
    sql, _ = compile_model(model, model.relationships(index))
    db = sqlite3.connect(":memory:")
    db.executescript(sql)
    return db


SCALAR_TYPES = """
<TypeDefinition Name="Code" UnderlyingType="Edm.String" MaxLength="3"/>
<EnumType Name="Status"><Member Name="Open"/><Member Name="Closed"/></EnumType>
<ComplexType Name="Address"><Property Name="City" Type="Edm.String"/></ComplexType>
"""


@pytest.mark.parametrize(
    ("declaration", "valid", "invalid", "storage"),
    [
        ('Type="Edm.Byte"', 255, 256, "integer"),
        ('Type="Edm.SByte"', -128, -129, "integer"),
        ('Type="Edm.Int16"', 32767, 32768, "integer"),
        ('Type="Edm.Int32"', -2147483648, -2147483649, "integer"),
        ('Type="Edm.Int64"', 2**63 - 1, "eight", "integer"),
        ('Type="Edm.Boolean"', 0, 2, "integer"),
        ('Type="Edm.Double"', 0.125, "many", "real"),
        (
            'Type="Edm.Decimal" Precision="19" Scale="4"',
            "123456789012345.6789",
            "1234567890123456.7890",
            "text",
        ),
        ('Type="Edm.Guid"', "01234567-89ab-cdef-0123-456789abcdef", "bad-guid", "text"),
        ('Type="Edm.Binary" MaxLength="3"', b"abc", b"abcd", "blob"),
        ('Type="S.Code"', "abc", "abcd", "text"),
        ('Type="S.Status"', 0, "Missing", "integer"),
        ('Type="Edm.DateTime"', "2024-02-29T10:30:00", "n/a", "text"),
        ('Type="Edm.Date"', "2024-02-29", "12:45:01", "text"),
        ('Type="Edm.TimeOfDay" Precision="7"', "23:59:58.1234567", "49:00:00", "text"),
        (
            'Type="Edm.DateTimeOffset" Precision="7"',
            "2024-04-05T23:10:11.1234567+02:00",
            "2024-04-05T23:10:11",
            "text",
        ),
    ],
)
def test_property_storage_and_boundaries(
    declaration: str, valid: SQLiteValue, invalid: SQLiteValue, storage: str
) -> None:
    model = model_with(
        SCALAR_TYPES
        + f"""
        <EntityType Name="Row"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Value" {declaration}/></EntityType>"""
    )
    with closing(database(model)) as db:
        db.execute("INSERT INTO Row VALUES (1,NULL)")
        db.execute("UPDATE Row SET Value=?", (valid,))
        assert db.execute("SELECT Value,typeof(Value) FROM Row").fetchone() == (valid, storage)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Row SET Value=?", (invalid,))


COMPOSITE = """
<EntityType Name="Bin"><Key><PropertyRef Name="Zone"/><PropertyRef Name="Slot"/></Key>
  <Property Name="Zone" Type="Edm.String" Nullable="false"/><Property Name="Slot" Type="Edm.Int32" Nullable="false"/>
</EntityType>
<EntityType Name="Parcel"><Key><PropertyRef Name="Id"/></Key>
  <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Region" Type="Edm.String"/>
  <Property Name="Position" Type="Edm.Int32"/>
  <NavigationProperty Name="Bin" Type="S.Bin">
    <ReferentialConstraint Property="Region" ReferencedProperty="Zone"/>
    <ReferentialConstraint Property="Position" ReferencedProperty="Slot"/>
    <Annotation Term="Semantics.RelationshipId" String="Location"/>
  </NavigationProperty>
</EntityType>
"""


@pytest.fixture
def relationship_index() -> dict:
    return {
        "relationships": [
            {
                "id": "Location",
                "ends": [
                    {"role": "bin", "type": "Shop.Bin", "multiplicity": "0..1"},
                    {"role": "parcel", "type": "Shop.Parcel", "multiplicity": "*"},
                ],
                "principal": "bin",
                "dependent": "parcel",
                "constraints": [
                    {"dependent": "Region", "principal": "Zone"},
                    {"dependent": "Position", "principal": "Slot"},
                ],
            }
        ]
    }


@pytest.mark.parametrize("use_index", [False, True])
def test_optional_composite_fk_enforces_order_and_null_groups(
    use_index: bool, relationship_index: dict
) -> None:
    with closing(database(model_with(COMPOSITE), relationship_index if use_index else None)) as db:
        fields = db.execute("PRAGMA foreign_key_list(Parcel)").fetchall()
        assert [(r[1], r[2], r[3], r[4]) for r in fields] == [
            (0, "Bin", "Region", "Zone"),
            (1, "Bin", "Position", "Slot"),
        ]
        db.execute("INSERT INTO Bin VALUES ('east',7)")
        db.execute("INSERT INTO Parcel VALUES (1,'east',7),(2,NULL,NULL)")
        for values in [("east", None), (None, 7), ("west", 7)]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Parcel VALUES (3,?,?)", values)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Bin VALUES ('east',7)")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("omitted", ["principal", "dependent"])
@pytest.mark.parametrize("reverse", [False, True])
def test_one_explicit_role_orients_the_companion_foreign_key(
    relationship_index: dict, omitted: str, reverse: bool
) -> None:
    relation = relationship_index["relationships"][0]
    del relation[omitted]
    if reverse:
        relation["ends"].reverse()
    with closing(database(model_with(COMPOSITE), relationship_index)) as db:
        pairs = db.execute(
            'SELECT "table","from","to" FROM pragma_foreign_key_list(?) ORDER BY seq', ("Parcel",)
        ).fetchall()
        assert pairs == [("Bin", "Region", "Zone"), ("Bin", "Position", "Slot")]


def test_decimal_scale_for_named_types_and_collection_items() -> None:
    model = model_with("""
        <TypeDefinition Name="Whole" UnderlyingType="Edm.Decimal" Precision="3"/>
        <TypeDefinition Name="Money" UnderlyingType="Edm.Decimal" Precision="4" Scale="2"/>
        <EntityType Name="Sale"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Units" Type="S.Whole"/>
          <Property Name="Prices" Type="Collection(S.Money)" Nullable="false"/>
        </EntityType>""")
    with closing(database(model)) as db:
        db.execute("INSERT INTO Sale VALUES (1,'999')")
        db.execute("INSERT INTO Sale__Prices VALUES (1,0,'99.99')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Sale SET Units='12.5'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Sale__Prices SET value='9.999'")


def test_legacy_decimal_keeps_unspecified_scale() -> None:
    model = Model("""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx">
      <DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Shop">
        <EntityType Name="Sale"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Amount" Type="Edm.Decimal"/>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    with closing(database(model)) as db:
        db.execute("INSERT INTO Sale VALUES (1,'123.456')")
        assert db.execute("SELECT Amount FROM Sale").fetchone() == ("123.456",)


def test_reference_resolves_alias_and_namespace_to_same_declared_type() -> None:
    declarations = COMPOSITE.replace('Name="Zone" Type="Edm.String"', 'Name="Zone" Type="S.Code"')
    declarations = declarations.replace(
        'Name="Region" Type="Edm.String"', 'Name="Region" Type="Shop.Code"'
    )
    with closing(database(model_with(SCALAR_TYPES + declarations))) as db:
        db.execute("INSERT INTO Bin VALUES ('abc',7)")
        db.execute("INSERT INTO Parcel VALUES (1,'abc',7)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Parcel SET Region='xyz'")


@pytest.mark.parametrize("many_to_many", [False, True])
def test_generated_relationship_columns_use_disambiguated_key_names(many_to_many: bool) -> None:
    target = "Collection(S.Bin)" if many_to_many else "S.Bin"
    model = model_with(f"""
        <EntityType Name="Bin"><Key><PropertyRef Name="Id"/><PropertyRef Name="ID"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="ID" Type="Edm.String" Nullable="false"/>
        </EntityType>
        <EntityType Name="Parcel"><Key><PropertyRef Name="Number"/></Key>
          <Property Name="Number" Type="Edm.Int32" Nullable="false"/><NavigationProperty Name="Bins" Type="{target}"/>
        </EntityType>""")
    with closing(database(model)) as db:
        db.execute("INSERT INTO Bin VALUES (1,'a')")
        if many_to_many:
            db.execute("INSERT INTO Parcel VALUES (9)")
            table = '"link_Shop.Parcel.Bins"'
        else:
            table = "Parcel"
        # Identify the generated columns by the actual SQLite foreign key.
        pairs = {
            r[4]: r[3] for r in db.execute(f"PRAGMA foreign_key_list({table})") if r[2] == "Bin"
        }
        assert set(pairs) == {"Id", "ID__2"}
        parcel = "source_Number" if many_to_many else "Number"
        insert = (
            f'INSERT INTO {table}("{parcel}","{pairs["Id"]}","{pairs["ID__2"]}") VALUES (?,?,?)'
        )
        db.execute(insert, (9, 1, "a"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f'UPDATE {table} SET "{pairs["ID__2"]}"=?', ("missing",))


@pytest.mark.parametrize("use_index", [False, True])
@pytest.mark.parametrize("action", ["Cascade", "SetNull", "SetDefault", "None"])
def test_deleting_principal_applies_declared_action(
    action: str, use_index: bool, relationship_index: dict
) -> None:
    partner = f"""<NavigationProperty Name="Parcels" Type="Collection(S.Parcel)" Partner="Bin">
        <OnDelete Action="{action}"/><Annotation Term="Semantics.RelationshipId" String="Location"/>
        </NavigationProperty>"""
    declarations = COMPOSITE.replace("</EntityType>", partner + "</EntityType>", 1)
    declarations = declarations.replace(
        'Name="Region" Type="Edm.String"', 'Name="Region" Type="Edm.String" DefaultValue="west"'
    )
    declarations = declarations.replace(
        'Name="Position" Type="Edm.Int32"', 'Name="Position" Type="Edm.Int32" DefaultValue="2"'
    )
    with closing(
        database(model_with(declarations), relationship_index if use_index else None)
    ) as db:
        db.execute("INSERT INTO Bin VALUES ('east',1),('west',2)")
        db.execute("INSERT INTO Parcel VALUES (10,'east',1),(20,'west',2)")
        delete = "DELETE FROM Bin WHERE Zone='east'"
        if action == "None":
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(delete)
        else:
            db.execute(delete)
        expected = {
            "Cascade": [],
            "SetNull": [(None, None)],
            "SetDefault": [("west", 2)],
            "None": [("east", 1)],
        }
        assert (
            db.execute("SELECT Region,Position FROM Parcel WHERE Id=10").fetchall()
            == expected[action]
        )
        assert db.execute("SELECT Region,Position FROM Parcel WHERE Id=20").fetchone() == (
            "west",
            2,
        )


@pytest.mark.parametrize("use_index", [False, True])
def test_deleting_the_fk_holder_cascades_to_its_composite_target(
    use_index: bool, relationship_index: dict
) -> None:
    declarations = COMPOSITE.replace(
        "<ReferentialConstraint", '<OnDelete Action="Cascade"/><ReferentialConstraint', 1
    )
    with closing(
        database(model_with(declarations), relationship_index if use_index else None)
    ) as db:
        db.execute("INSERT INTO Bin VALUES ('east',1),('west',2)")
        db.execute("INSERT INTO Parcel VALUES (10,'east',1),(20,'east',1),(30,NULL,NULL)")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("DELETE FROM Parcel WHERE Id=10")
        assert db.execute("SELECT count(*) FROM Parcel").fetchone() == (3,)
        db.execute("UPDATE Parcel SET Region=NULL, Position=NULL WHERE Id=20")
        db.execute("DELETE FROM Parcel WHERE Id IN (10,30)")
        assert db.execute("SELECT Zone, Slot FROM Bin").fetchall() == [("west", 2)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_indexed_self_reference_cascades_from_the_correct_end() -> None:
    declarations = """
        <EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="NextId" Type="Edm.Int32"/>
          <NavigationProperty Name="Next" Type="S.Node" Partner="Previous">
            <ReferentialConstraint Property="NextId" ReferencedProperty="Id"/>
            <Annotation Term="Semantics.RelationshipId" String="Sequence"/>
          </NavigationProperty>
          <NavigationProperty Name="Previous" Type="S.Node" Partner="Next">
            <OnDelete Action="Cascade"/><Annotation Term="Semantics.RelationshipId" String="Sequence"/>
          </NavigationProperty>
        </EntityType>"""
    index = {
        "relationships": [
            {
                "id": "Sequence",
                "principal": "next",
                "dependent": "previous",
                "ends": [
                    {"role": role, "type": "S.Node", "multiplicity": "0..1"}
                    for role in ("next", "previous")
                ],
                "constraints": [{"dependent": "NextId", "principal": "Id"}],
            }
        ]
    }
    with closing(database(model_with(declarations), index)) as db:
        db.execute("INSERT INTO Node VALUES (1,NULL),(2,1),(3,2),(4,NULL)")
        db.execute("DELETE FROM Node WHERE Id=2")
        assert db.execute("SELECT Id FROM Node ORDER BY Id").fetchall() == [(1,), (4,)]


PATH_KEY = """
<TypeDefinition Name="Code" UnderlyingType="Edm.String" MaxLength="3"/>
<ComplexType Name="Area"><Property Name="Code" Type="S.Code" Nullable="false"/>
  <Property Name="Title" Type="Edm.String"/></ComplexType>
<ComplexType Name="Address"><Property Name="Area" Type="S.Area" Nullable="false"/></ComplexType>
<EntityType Name="SpecialBin" BaseType="S.Bin"><Property Name="Priority" Type="Edm.Int32"/></EntityType>
<EntityType Name="Bin"><Key><PropertyRef Name="Slot"/><PropertyRef Name="Site/Area/Code" Alias="Zone"/></Key>
  <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/>
  <Property Name="Slot" Type="Edm.Int32" Nullable="false"/>
  <Property Name="Site" Type="S.Address" Nullable="false"/>
</EntityType>
<EntityType Name="Parcel"><Key><PropertyRef Name="Id"/></Key>
  <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Slot" Type="Edm.Int32"/>
  <Property Name="Region" Type="Shop.Code"/>
  <NavigationProperty Name="Bin" Type="S.Bin">
    <ReferentialConstraint Property="Slot" ReferencedProperty="Slot"/>
    <ReferentialConstraint Property="Region" ReferencedProperty="Site/Area/Code"/>
  </NavigationProperty>
</EntityType>
"""


def test_nested_key_paths_enforce_identity_across_entity_relationship_and_collection_tables() -> (
    None
):
    model = model_with(PATH_KEY)
    sql, report = compile_model(model, model.relationships())
    for entity in ("Shop.Bin", "Shop.SpecialBin"):
        mapping = report["entities"][entity]
        assert mapping["key"] == ["Slot", "Site/Area/Code"]
        assert mapping["key_aliases"] == {"Site/Area/Code": "Zone"}
        assert mapping["properties"]["Site/Area/Code"]["column"] == "Zone"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert [r[1] for r in db.execute("PRAGMA table_info(SpecialBin)")] == [
            "Slot",
            "Zone",
            "Priority",
        ]
        db.execute("INSERT INTO Bin(Slot,Zone,Site__Area__Title) VALUES (1,'abc','North')")
        db.execute("INSERT INTO SpecialBin(Slot,Zone,Priority) VALUES (1,'abc',4)")
        db.execute("INSERT INTO Bin__Tags VALUES (1,'abc',0,'x')")
        db.execute("INSERT INTO Parcel VALUES (9,1,'abc')")
        for statement in [
            "INSERT INTO Bin(Slot,Zone) VALUES (1,'abc')",
            "INSERT INTO Bin(Slot,Zone) VALUES (2,'long')",
            "UPDATE Parcel SET Region='bad'",
            "UPDATE Bin__Tags SET owner__Zone='bad'",
            "UPDATE SpecialBin SET Zone='bad'",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        db.execute("DELETE FROM Parcel")
        db.execute("DELETE FROM Bin")
        assert db.execute("SELECT count(*) FROM SpecialBin").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM Bin__Tags").fetchone() == (0,)


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('Alias="Zone"', "", "alias"),
        ('Alias="Zone"', 'Alias="Slot"', "alias"),
        ('Name="Site/Area/Code"', 'Name="Site/Area/Missing"', "key path"),
        (
            'Name="Site" Type="S.Address" Nullable="false"',
            'Name="Site" Type="S.Address"',
            "nullable",
        ),
        ('Name="Code" Type="S.Code" Nullable="false"', 'Name="Code" Type="S.Code"', "nullable"),
        ('Name="Site/Area/Code"', 'Name="Tags/Code"', "key path"),
    ],
)
def test_invalid_nested_keys_identify_the_model_error(old: str, new: str, message: str) -> None:
    model = model_with(PATH_KEY.replace(old, new))
    with pytest.raises(ValueError, match=message):
        compile_model(model, model.relationships())


def test_companion_cannot_override_declared_mapping(relationship_index: dict) -> None:
    relationship_index["relationships"][0]["constraints"][0]["dependent"] = "Position"
    with pytest.raises(ValueError, match="fields disagree"):
        model_with(COMPOSITE).relationships(relationship_index)


def test_many_to_many_uses_one_link_table_and_enforces_both_keys() -> None:
    model = model_with("""
      <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Tags" Type="Collection(S.Tag)" Partner="Items"/></EntityType>
      <EntityType Name="Tag"><Key><PropertyRef Name="Code"/></Key><Property Name="Code" Type="Edm.String" Nullable="false"/>
        <NavigationProperty Name="Items" Type="Collection(S.Item)" Partner="Tags"/></EntityType>""")
    with closing(database(model)) as db:
        assert db.execute("SELECT count(*) FROM sqlite_schema WHERE type='table'").fetchone() == (
            3,
        )
        link = '"link_Shop.Item.Tags"'
        db.execute("INSERT INTO Item VALUES (1)")
        db.execute("INSERT INTO Tag VALUES ('a')")
        db.execute(f"INSERT INTO {link}(source_Id,target_Code) VALUES (1,'a')")
        for pair in [(1, "a"), (2, "a"), (1, "b")]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT INTO {link}(source_Id,target_Code) VALUES (?,?)", pair)


def test_names_and_defaults_survive_sqlite_identifier_rules() -> None:
    model = model_with("""
      <EntityType Name="Order"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="ID" Type="Edm.String" DefaultValue="it's ready"/>
      <Property Name="ID__2" Type="Edm.Boolean" DefaultValue="true"/>
      </EntityType>""")
    sql, report = compile_model(model, [])
    assert report["summary"]["renamed_columns"] == [
        {"entity": "Shop.Order", "property": "ID", "column": "ID__3"}
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO "Order"(Id) VALUES (1)')
        assert db.execute('SELECT ID__3,ID__2 FROM "Order"').fetchone() == ("it's ready", 1)


@pytest.mark.parametrize(
    ("declaration", "message"),
    [
        ('<EntityType Name="MissingKey"/>', "primary key"),
        ('<EntityType Name="Cycle" BaseType="S.Cycle"/>', "BaseType"),
        ('<EntityType Name="Child" BaseType="S.Missing"/>', "BaseType"),
        ('<EntityType Name="Same"/><EntityType Name="Same"/>', "Duplicate declaration"),
        (
            COMPOSITE.replace(
                '<Property Name="Region"',
                '<Property Name="Other" Type="Edm.Unknown"/><Property Name="Region"',
            ),
            "unsupported property type",
        ),
        (
            COMPOSITE.replace('ReferencedProperty="Slot"', 'ReferencedProperty="Absent"'),
            "unresolved constraint property",
        ),
    ],
)
def test_invalid_models_have_actionable_errors(declaration: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        model = model_with(declaration)
        compile_model(model, model.relationships())


def test_optional_and_inherited_complex_members_are_individual_columns() -> None:
    model = model_with("""
      <ComplexType Name="City"><Property Name="Name" Type="Edm.String" Nullable="false" MaxLength="4"/></ComplexType>
      <ComplexType Name="Place"><Property Name="City" Type="S.City" Nullable="false"/></ComplexType>
      <ComplexType Name="Venue" BaseType="S.Place"><Property Name="Level" Type="Edm.Int32"/></ComplexType>
      <EntityType Name="Event"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Site" Type="S.Venue"/></EntityType>""")
    with closing(database(model)) as db:
        assert [r[1] for r in db.execute("PRAGMA table_info(Event)")] == [
            "Id",
            "Site__present",
            "Site__City__Name",
            "Site__Level",
        ]
        db.execute("INSERT INTO Event(Id) VALUES (1)")
        for params in [(0, "Rome"), (1, None), (1, "London")]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Event SET Site__present=?, Site__City__Name=?", params)
        db.execute("UPDATE Event SET Site__present=1, Site__City__Name='Rome'")
        assert db.execute("SELECT Id FROM Event WHERE Site__City__Name='Rome'").fetchall() == [(1,)]


def test_owned_collections_enforce_order_owner_and_typed_members() -> None:
    model = model_with("""
      <ComplexType Name="Entry"><Property Name="Qty" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/></ComplexType>
      <EntityType Name="Cart"><Key><PropertyRef Name="Region"/><PropertyRef Name="Id"/></Key>
        <Property Name="Region" Type="Edm.String" Nullable="false"/><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Lines" Type="Collection(S.Entry)"/></EntityType>""")
    with closing(database(model)) as db:
        db.execute("INSERT INTO Cart VALUES ('north',1)")
        db.execute("INSERT INTO Cart__Lines(owner__Region,owner__Id,ordinal) VALUES ('north',1,0)")
        line = "INSERT INTO Cart__Lines(owner__Region,owner__Id,ordinal,value__present,value__Qty) VALUES (?,?,?,?,?)"
        for args in [
            ("west", 1, 0, 1, 5),
            ("north", 1, 0, 1, 5),
            ("north", 1, -1, 1, 5),
            ("north", 1, 1, 1, None),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(line, args)
        db.execute(line, ("north", 1, 1, 1, 5))
        tag = """INSERT INTO Cart__Lines__value__Tags(owner__owner__Region,owner__owner__Id,owner__ordinal,ordinal,value)
                 VALUES ('north',1,?,0,'gift')"""
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(tag, (0,))
        db.execute(tag, (1,))
        assert db.execute("SELECT sum(value__Qty) FROM Cart__Lines").fetchone() == (5,)
        db.execute("DELETE FROM Cart")
        assert db.execute("SELECT count(*) FROM Cart__Lines__value__Tags").fetchone() == (0,)


def test_spatial_point_uses_typed_coordinates() -> None:
    model = model_with("""
      <EntityType Name="Stop"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Position" Type="Edm.GeographyPoint" Nullable="false"/></EntityType>""")
    with closing(database(model)) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Stop(Id) VALUES (1)")
        db.execute("INSERT INTO Stop(Id,Position__X,Position__Y) VALUES (1,-79.4,43.6)")
        assert db.execute("SELECT Position__Y FROM Stop").fetchone() == (43.6,)


def test_mutually_recursive_complex_collection_reports_unsupported_edge() -> None:
    model = model_with(
        """
        <ComplexType Name="Branch"><Property Name="Leaves" Type="Collection(S.Node)"/></ComplexType>
        <ComplexType Name="Node"><Property Name="Branches" Type="Collection(S.Branch)"/></ComplexType>
        <EntityType Name="Tree"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Root" Type="S.Node"/></EntityType>"""
    )
    with pytest.raises(ValueError, match="recursive complex type"):
        compile_model(model, [])
