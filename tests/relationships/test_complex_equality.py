"""Exercise whole complex referential values through ordinary SQLite writes."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop" Alias="S">
    <ComplexType Name="Coordinates"><Property Name="Height" Type="Edm.Double"/></ComplexType>
    <ComplexType Name="LocalAddress"><Property Name="Street" Type="Edm.String" DefaultValue="Main"/>
      <Property Name="Location" Type="S.Coordinates"/><Property Name="Amount" Type="Edm.Decimal"/></ComplexType>
    <ComplexType Name="PostalAddress"><Property Name="Amount" Type="Edm.Decimal"/>
      <Property Name="Street" Type="Edm.String"/><Property Name="Location" Type="S.Coordinates"/></ComplexType>
    <EntityType Name="Office"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Postal" Type="S.PostalAddress"/>
      <NavigationProperty Name="Orders" Type="Collection(S.Order)" Partner="Office">
        <OnDelete Action="None"/></NavigationProperty></EntityType>
    <EntityType Name="Order"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="OfficeId" Type="Edm.Int32"/>
      <Property Name="Delivery" Type="S.LocalAddress"/>
      <NavigationProperty Name="Office" Type="S.Office" Partner="Orders">
        <ReferentialConstraint Property="OfficeId" ReferencedProperty="Id"/>
        <ReferentialConstraint Property="Delivery" ReferencedProperty="Postal"/>
      </NavigationProperty></EntityType>
  </Schema></DataServices></Edmx>"""


def recipe(xml: str | bytes = METADATA) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


def test_whole_value_requires_matching_presence_and_members_on_the_same_target() -> None:
    ddl, report = recipe()
    (value,) = report["relationships"][0]["value_constraints"]
    assert (value["dependent"], value["principal"]) == ("Delivery", "Postal")
    members = {m["path"]: m for m in value["members"]}
    assert members[""]["presence_columns"] == ["Delivery__present", "Postal__present"]
    assert members["Location"]["presence_columns"] == [
        "Delivery__Location__present",
        "Postal__Location__present",
    ]
    assert members["Location/Height"]["columns"] == [
        "Delivery__Location__Height",
        "Postal__Location__Height",
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Office(Id) VALUES (1)")
        db.execute("INSERT INTO Office(Id,Postal__present) VALUES (2,1)")
        db.execute(
            "INSERT INTO Office(Id,Postal__present,Postal__Location__present,Postal__Location__Height,"
            "Postal__Street,Postal__Amount) VALUES (3,1,1,'-0','Main','4')"
        )
        db.execute('INSERT INTO "Order"(Id,OfficeId) VALUES (10,1)')
        db.execute('INSERT INTO "Order"(Id,OfficeId,Delivery__present) VALUES (20,2,1)')
        db.execute(
            'INSERT INTO "Order"(Id,OfficeId,Delivery__present,Delivery__Location__present,'
            "Delivery__Location__Height,Delivery__Street,Delivery__Amount) VALUES (30,3,1,1,0,'Main','4')"
        )
        for update in (
            'UPDATE "Order" SET OfficeId=2 WHERE Id=10',
            'UPDATE "Order" SET OfficeId=1 WHERE Id=20',
            'UPDATE "Order" SET Delivery__Location__present=1 WHERE Id=20',
            "UPDATE Office SET Postal__Street='West' WHERE Id=3",
            """UPDATE "Order" SET Delivery__Amount='5' WHERE Id=30""",
            """UPDATE "Order" SET Delivery__Location__Height='NaN' WHERE Id=30""",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(update)
        db.execute("UPDATE \"Order\" SET OfficeId=NULL,Delivery__Street='West' WHERE Id=30")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("action", ["SetNull", "SetDefault", "Cascade"])
def test_delete_resets_whole_value_including_nested_markers(action: str) -> None:
    xml = METADATA.replace('Action="None"', f'Action="{action}"')
    xml = xml.replace(
        'Name="OfficeId" Type="Edm.Int32"', 'Name="OfficeId" Type="Edm.Int32" DefaultValue="7"'
    )
    ddl, _ = recipe(xml)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Office(Id) VALUES (7)")
        db.execute(
            "INSERT INTO Office(Id,Postal__present,Postal__Location__present,Postal__Street) VALUES (1,1,1,'Main')"
        )
        db.execute(
            'INSERT INTO "Order"(Id,OfficeId,Delivery__present,Delivery__Location__present,Delivery__Street)'
            " VALUES (2,1,1,1,'Main')"
        )
        db.execute("DELETE FROM Office WHERE Id=1")
        expected = {"SetDefault": [(7, 0, 0, None)], "SetNull": [(None, 0, 0, None)], "Cascade": []}
        assert (
            db.execute(
                "SELECT OfficeId,Delivery__present,Delivery__Location__present,Delivery__Street "
                'FROM "Order"'
            ).fetchall()
            == expected[action]
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
@pytest.mark.parametrize("carrier_first", [True, False])
def test_reset_keeps_independent_reference_with_a_path_like_companion_id(
    action: str, carrier_first: bool
) -> None:
    carrier_id = "Delivery/Location/Carrier"
    office_tag = '<Annotation Term="Semantics.RelationshipId" String="AssignedOffice"/>'
    xml = METADATA.replace(
        '<OnDelete Action="None"/>', office_tag + f'<OnDelete Action="{action}"/>'
    )
    xml = xml.replace(
        '<ReferentialConstraint Property="OfficeId"',
        office_tag + '<ReferentialConstraint Property="OfficeId"',
    )
    xml = xml.replace(
        '<EntityType Name="Order">',
        """<EntityType Name="Carrier"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType><EntityType Name="Order">""",
    )
    xml = xml.replace(
        '<NavigationProperty Name="Office"',
        f"""<NavigationProperty Name="Carrier" Type="S.Carrier">
        <Annotation Term="Semantics.RelationshipId" String="{carrier_id}"/></NavigationProperty>
        <NavigationProperty Name="Office" """,
    )
    xml = xml.replace(
        'Name="OfficeId" Type="Edm.Int32"', 'Name="OfficeId" Type="Edm.Int32" DefaultValue="7"'
    )
    order = {"role": "order", "type": "Shop.Order", "multiplicity": "*"}
    office = {
        "id": "AssignedOffice",
        "ends": [{"role": "office", "type": "Shop.Office", "multiplicity": "0..1"}, order],
        "constraints": [
            {"dependent": "OfficeId", "principal": "Id"},
            {"dependent": "Delivery", "principal": "Postal"},
        ],
    }
    carrier = {
        "id": carrier_id,
        "ends": [{"role": "carrier", "type": "Shop.Carrier", "multiplicity": "0..1"}, order],
        "constraints": [],
    }
    model = Model(xml)
    index = {"relationships": [carrier, office] if carrier_first else [office, carrier]}
    sql, report = compile_model(model, model.relationships(index))
    rel = next(r for r in report["relationships"] if r["id"] == carrier_id)
    column, key = rel["sql_columns"][0]
    assert (column, key) == (carrier_id + "_Id", "Id")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Carrier(Id) VALUES (9)")
        db.execute("INSERT INTO Office(Id) VALUES (7)")
        db.execute(
            "INSERT INTO Office(Id,Postal__present,Postal__Location__present,Postal__Street) VALUES (1,1,1,'Main')"
        )
        db.execute(
            f"""INSERT INTO "Order"(Id,OfficeId,"{column}",Delivery__present,Delivery__Location__present,Delivery__Street)
                       VALUES (2,1,9,1,1,'Main')"""
        )
        db.execute("DELETE FROM Office WHERE Id=1")
        assert (
            db.execute(
                f'''SELECT OfficeId,Delivery__present,Delivery__Location__present,Delivery__Street,"{column}"
                              FROM "Order"'''
            ).fetchone()
            == (7 if action == "SetDefault" else None, 0, 0, None, 9)
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Carrier WHERE Id=9")


def test_required_nested_member_compares_its_effective_presence_separately_from_the_root() -> None:
    xml = METADATA.replace(
        'Name="Street" Type="Edm.String"/><Property Name="Location" Type="S.Coordinates"/>',
        'Name="Street" Type="Edm.String"/><Property Name="Location" Type="S.Coordinates" Nullable="false"/>',
    )
    ddl, _ = recipe(xml)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Office(Id,Postal__present) VALUES (1,1),(2,0)")
        db.execute(
            'INSERT INTO "Order"(Id,OfficeId,Delivery__present,Delivery__Location__present) VALUES (1,1,1,1)'
        )
        db.execute('INSERT INTO "Order"(Id,OfficeId) VALUES (2,2)')
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE "Order" SET Delivery__Location__present=0 WHERE Id=1')
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Office SET Postal__present=0 WHERE Id=1")


def test_required_object_cannot_be_reset_to_null() -> None:
    xml = METADATA
    for name, typ in (
        ("Delivery", "S.LocalAddress"),
        ("Postal", "S.PostalAddress"),
        ("Office", "S.Office"),
        ("OfficeId", "Edm.Int32"),
    ):
        declaration = f'Name="{name}" Type="{typ}"'
        xml = xml.replace(declaration, declaration + ' Nullable="false"')
    ddl, _ = recipe(xml.replace('Action="None"', 'Action="SetNull"'))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Office(Id) VALUES (1),(2)")
        db.execute('INSERT INTO "Order"(Id,OfficeId,Delivery__Street) VALUES (3,1,NULL)')
        with pytest.raises(sqlite3.IntegrityError, match="required complex"):
            db.execute("DELETE FROM Office WHERE Id=1")
        db.execute("DELETE FROM Office WHERE Id=2")


def test_inferred_identity_and_required_parent_object_with_no_scalar_members() -> None:
    xml = METADATA.replace(
        '<ComplexType Name="Coordinates">',
        '<ComplexType Name="Empty"/><ComplexType Name="Coordinates">',
    )
    xml = xml.replace(
        'Name="Postal" Type="S.PostalAddress"', 'Name="Postal" Type="S.Empty" Nullable="false"'
    )
    xml = xml.replace('Name="Delivery" Type="S.LocalAddress"', 'Name="Delivery" Type="S.Empty"')
    xml = xml.replace('<ReferentialConstraint Property="OfficeId" ReferencedProperty="Id"/>', "")
    ddl, report = recipe(xml)
    (rel,) = report["relationships"]
    (key,) = rel["inferred_key_columns"]
    (marker,) = rel["value_constraints"][0]["members"]
    assert marker["presence_columns"] == ["Delivery__present", None]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute(f'INSERT INTO "Order"(Id,"{key}",Delivery__present) VALUES (2,1,1)')
        db.execute("INSERT INTO Office(Id) VALUES (1)")
        db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE "Order" SET Delivery__present=0')
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reset_preserves_a_complex_value_shared_through_one_of_its_members() -> None:
    xml = METADATA.replace('Action="None"', 'Action="SetNull"').replace(
        '<NavigationProperty Name="Office" Type="S.Office"',
        """
        <Property Name="BillingId" Type="Edm.Int32"/>
        <NavigationProperty Name="Billing" Type="S.Office">
          <ReferentialConstraint Property="BillingId" ReferencedProperty="Id"/>
          <ReferentialConstraint Property="Delivery/Street" ReferencedProperty="Postal/Street"/>
        </NavigationProperty>
        <NavigationProperty Name="Office" Type="S.Office" """,
    )
    ddl, report = recipe(xml)
    shared = next(r for r in report["relationships"] if r.get("on_delete") == "SetNull")
    assert "Delivery" in shared["shared_dependent_properties"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute(
            "INSERT INTO Office(Id,Postal__present,Postal__Street) VALUES (1,1,'a'),(2,1,'a')"
        )
        db.execute(
            'INSERT INTO "Order"(Id,OfficeId,BillingId,Delivery__present,Delivery__Street) '
            "VALUES (3,1,2,1,'a')"
        )
        db.execute("DELETE FROM Office WHERE Id=1")
        assert db.execute(
            'SELECT OfficeId,BillingId,Delivery__present,Delivery__Street FROM "Order"'
        ).fetchone() == (None, 2, 1, "a")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        (
            'Name="Height" Type="Edm.Double"',
            'Name="Height" Type="Collection(Edm.Double)"',
            "Location/Height",
        ),
        ('Name="Coordinates"', 'Name="Coordinates" OpenType="true"', "open or polymorphic"),
        (
            '<EntityType Name="Office">',
            '<ComplexType Name="Geo" BaseType="S.Coordinates"/><EntityType Name="Office">',
            "open or polymorphic",
        ),
        (
            '<Property Name="Street" Type="Edm.String"/>',
            '<Property Name="Street" Type="Edm.Int32"/>',
            "member shapes",
        ),
    ],
)
def test_unrepresentable_value_comparisons_fail_during_compilation(
    old: str, new: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        recipe(METADATA.replace(old, new))
