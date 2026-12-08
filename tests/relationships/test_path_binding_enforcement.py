"""Exercise named origins for navigation paths against stock SQLite offline."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import names, q

TRIPPIN = "Microsoft.OData.SampleService.Models.TripPin"
# Minimal independent model of the published Flight/Airline spelling. The second
# set of airlines makes a wrong-origin row expressible with the same entity key.
TRIP_CAST = f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.0">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="{TRIPPIN}" Alias="T">
    <EntityType Name="Person">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Trips" Type="Collection(T.Trip)" ContainsTarget="true"/>
    </EntityType>
    <EntityType Name="Trip">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="PlanItems" Type="Collection(T.PlanItem)" ContainsTarget="true"/>
    </EntityType>
    <EntityType Name="PlanItem">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityType Name="PublicTransportation" BaseType="T.PlanItem"/>
    <EntityType Name="Flight" BaseType="T.PublicTransportation">
      <NavigationProperty Name="Airline" Type="T.Airline"/>
    </EntityType>
    <EntityType Name="Airline">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityContainer Name="Api">
      <EntitySet Name="People" EntityType="T.Person">
        <NavigationPropertyBinding Path="{TRIPPIN}.Flight/Airline" Target="Airlines"/>
      </EntitySet>
      <EntitySet Name="Guests" EntityType="T.Person"/>
      <EntitySet Name="Airlines" EntityType="T.Airline"/>
      <EntitySet Name="OtherAirlines" EntityType="T.Airline"/>
    </EntityContainer>
  </Schema></DataServices>
</Edmx>"""

CASTS = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
    <EntityType Name="Account">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Contact" Type="D.Person"/>
    </EntityType>
    <EntityType Name="Member" BaseType="D.Account"/>
    <EntityType Name="Person">
      <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityType Name="Staff" BaseType="D.Person"/>
    <EntityContainer Name="Api">
      <EntitySet Name="Accounts" EntityType="D.Account">
        <NavigationPropertyBinding Path="Contact" Target="Default"/>
        <NavigationPropertyBinding Path="{specialized}" Target="Special"/>
      </EntitySet>
      <EntitySet Name="Default" EntityType="D.Person"/>
      <EntitySet Name="Special" EntityType="D.Person"/>
    </EntityContainer>
  </Schema></DataServices>
</Edmx>"""


def insert(db: sqlite3.Connection, table: str, values: dict) -> None:
    """Write a physical row by its mapped column names."""
    markers = ", ".join("?" for _ in values)
    db.execute(
        f"INSERT INTO {q(table)} ({names(values)}) VALUES ({markers})", tuple(values.values())
    )


def relationship(report: dict, navigation: str) -> dict:
    """Find the compiled FK for a single navigation declaration."""
    (found,) = [r for r in report["relationships"] if navigation in r["navigation_sources"]]
    return found


def fk_values(relation: dict, target: dict) -> dict:
    """Build the physical FK tuple for a referenced entity."""
    return {child: target[parent] for child, parent in relation["sql_columns"]}


@pytest.mark.parametrize("explicit", [False, True])
def test_trippin_flight_airline_uses_the_containment_owner_and_target_origin(
    explicit: bool,
) -> None:
    cast = f"{TRIPPIN}.Flight/Airline"
    path = f"Trips/PlanItems/{cast}"
    model = Model(TRIP_CAST.replace(f'Path="{cast}"', f'Path="{path}"') if explicit else TRIP_CAST)
    sql, report = compile_model(model, model.relationships())
    flight = relationship(report, f"{TRIPPIN}.Flight.Airline")
    trip = relationship(report, f"{TRIPPIN}.Person.Trips")
    plan = relationship(report, f"{TRIPPIN}.Trip.PlanItems")
    (expected,) = report["path_binding_enforcement"]
    assert expected["path"] == path and expected["resource"] == f"{TRIPPIN}.Api/People"
    assert expected["declared_path"] == (path if explicit else cast)
    (coverage,) = [row for row in report["coverage"]["features"] if row["kind"] == "binding"]
    assert coverage["target"] == f"{TRIPPIN}.Api/People/{expected['declared_path']}"
    assert coverage["status"] == "sqlite_enforced"
    origins = {
        name: f"{TRIPPIN}.Api/{name}" for name in ("People", "Guests", "Airlines", "OtherAirlines")
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            for name in ("Airlines", "OtherAirlines"):
                insert(db, "Airline", {"@set": origins[name], "Id": 1})
            for i, people in enumerate(("People", "Guests"), 1):
                person = {"@set": origins[people], "Id": 1}
                trip_key = {"@set": f"opaque-trip-{i}", "Id": 2}
                plan_key = {"@set": f"opaque-plan-{i}", "Id": 3}
                insert(db, "Person", person)
                insert(db, "Trip", trip_key | fk_values(trip, person))
                insert(db, "PlanItem", plan_key | fk_values(plan, trip_key))
                insert(db, "PublicTransportation", plan_key)
            insert(
                db,
                "Flight",
                {"@set": "opaque-plan-1", "Id": 3}
                | fk_values(flight, {"@set": origins["Airlines"], "Id": 1}),
            )
            # This source has a different root origin and no Airline binding.
            insert(
                db,
                "Flight",
                {"@set": "opaque-plan-2", "Id": 3}
                | fk_values(flight, {"@set": origins["OtherAirlines"], "Id": 1}),
            )
        set_column = next(child for child, parent in flight["sql_columns"] if parent == "@set")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(
                f'UPDATE Flight SET {q(set_column)}=? WHERE "@set"=?',
                (origins["OtherAirlines"], "opaque-plan-1"),
            )
        assert db.execute(
            f'SELECT {q(set_column)} FROM Flight WHERE "@set"=?', ("opaque-plan-1",)
        ).fetchone() == (origins["Airlines"],)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("specialized", ["D.Member/Contact", "Contact/D.Staff"])
def test_narrow_cast_binding_overrides_an_uncast_default(specialized: str) -> None:
    model = Model(CASTS.format(specialized=specialized))
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    key_fields = fk_values(rel, {"@set": "Demo.Api/Default", "Id": 1})
    set_column = next(child for child, parent in rel["sql_columns"] if parent == "@set")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            for origin in ("Demo.Api/Default", "Demo.Api/Special"):
                insert(db, "Person", {"@set": origin, "Id": 1})
            insert(db, "Account", {"Id": 1, **key_fields})
        membership = "Member" if specialized.startswith("D.") else "Staff"
        member = {"Id": 1} if membership == "Member" else {"@set": "Demo.Api/Default", "Id": 1}
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            insert(db, membership, member)
        with db:
            # The same transaction may fix the relationship while changing the
            # stored subtype. The order of the two writes is immaterial.
            if membership == "Staff":
                insert(db, "Staff", {"@set": "Demo.Api/Special", "Id": 1})
            else:
                insert(db, "Member", member)
            db.execute(f"UPDATE Account SET {q(set_column)}='Demo.Api/Special'")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(f"DELETE FROM {q(membership)}")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_abbreviated_cast_requires_unambiguous_containment() -> None:
    metadata = TRIP_CAST.replace(
        '<NavigationProperty Name="Trips" Type="Collection(T.Trip)" ContainsTarget="true"/>',
        '<NavigationProperty Name="Trips" Type="Collection(T.Trip)" ContainsTarget="true"/>'
        '<NavigationProperty Name="ArchivedTrips" Type="Collection(T.Trip)" ContainsTarget="true"/>',
    )
    model = Model(metadata)
    with pytest.raises(ValueError, match="ambiguous containment path"):
        compile_model(model, model.relationships())


def test_most_specific_target_cast_applies_to_link_table_rows() -> None:
    metadata = CASTS.format(specialized="Contact/D.Staff").replace(
        'Name="Contact" Type="D.Person"', 'Name="Contact" Type="Collection(D.Person)"'
    )
    model = Model(metadata)
    sql, report = compile_model(model, model.relationships())
    rel = relationship(report, "Demo.Account.Contact")
    source = rel["navigation_sources"]["Demo.Account.Contact"]
    target = "dependent" if source == "principal" else "principal"
    source_columns = {column: {"Id": 1}[key] for column, key in rel["link_columns"][source]}

    def link(db: sqlite3.Connection, origin: str, person: int) -> None:
        key = {"@set": origin, "Id": person}
        insert(
            db,
            rel["link_table"],
            source_columns | {column: key[field] for column, field in rel["link_columns"][target]},
        )

    default, special = "Demo.Api/Default", "Demo.Api/Special"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(db, "Account", {"Id": 1})
            for origin in (default, special):
                insert(db, "Person", {"@set": origin, "Id": 1})
                insert(db, "Person", {"@set": origin, "Id": 2})
                insert(db, "Staff", {"@set": origin, "Id": 2})
            link(db, default, 1)
            link(db, special, 2)
        for wrong in ((special, 1), (default, 2)):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
                link(db, *wrong)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("owner_layout", "complex_leaf"),
    [
        ("direct", True),
        ("inline", False),
        ("inline", True),
        ("collection", False),
        ("collection", True),
    ],
)
def test_binding_follows_the_specific_containment_owner_and_complex_occurrence(
    owner_layout: str, complex_leaf: bool
) -> None:
    if owner_layout == "direct":
        properties = """
          <NavigationProperty Name="Left" Type="Collection(D.Part)" ContainsTarget="true"/>
          <NavigationProperty Name="Right" Type="Collection(D.Part)" ContainsTarget="true"/>"""
        left, right = "Left", "Right"
    else:
        value_type = "D.Group" if owner_layout == "inline" else "Collection(D.Group)"
        properties = f"""
          <Property Name="Left" Type="{value_type}" Nullable="false"/>
          <Property Name="Right" Type="{value_type}" Nullable="false"/>"""
        left, right = "Left/Parts", "Right/Parts"
    leaf = "Details/Ref" if complex_leaf else "Ref"
    part_property = (
        '<Property Name="Details" Type="D.Details" Nullable="false"/>'
        if complex_leaf
        else '<NavigationProperty Name="Ref" Type="D.Target"/>'
    )
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
        <ComplexType Name="Group">
          <NavigationProperty Name="Parts" Type="Collection(D.Part)" ContainsTarget="true"/>
        </ComplexType>
        <ComplexType Name="Details"><NavigationProperty Name="Ref" Type="D.Target"/></ComplexType>
        <EntityType Name="Root">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          {properties}
        </EntityType>
        <EntityType Name="Part">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          {part_property}
        </EntityType>
        <EntityType Name="Target">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        </EntityType>
        <EntityContainer Name="Api">
          <EntitySet Name="Roots" EntityType="D.Root">
            <NavigationPropertyBinding Path="{left}/{leaf}" Target="First"/>
            <NavigationPropertyBinding Path="{right}/{leaf}" Target="Second"/>
          </EntitySet>
          <EntitySet Name="Guests" EntityType="D.Root"/>
          <EntitySet Name="First" EntityType="D.Target"/>
          <EntitySet Name="Second" EntityType="D.Target"/>
        </EntityContainer>
      </Schema></DataServices>
    </Edmx>""")
    sql, report = compile_model(model, model.relationships())
    if complex_leaf:
        (ref,) = report["complex_navigations"]["Demo.Details.Ref"]["locations"]
    else:
        ref = relationship(report, "Demo.Part.Ref")
    assert {
        (entry["declared_path"], entry["target"]) for entry in report["path_binding_enforcement"]
    } == {(f"{left}/{leaf}", "Demo.Api/First"), (f"{right}/{leaf}", "Demo.Api/Second")}
    set_col = next(child for child, parent in ref["sql_columns"] if parent == "@set")

    def write_part(db: sqlite3.Connection, side: str, source_set: str, target_set: str) -> None:
        origin = f"Demo.Api/{source_set}"
        part_scope = f"opaque-{source_set}-{side}"
        owner = {"@set": origin, "Id": 1}
        if owner_layout == "direct":
            containment = relationship(report, f"Demo.Root.{side}")
        else:
            (containment,) = [
                loc
                for loc in report["containment_targets"]["Demo.Group.Parts"]["locations"]
                if loc["source_path"] == f"{side}/Parts"
            ]
            if owner_layout == "collection":
                (layout,) = [c for c in report["collections"] if c["property"] == side]
                owner = {child: owner[parent] for child, parent in layout["owner_reference"]}
                owner[layout["position"]] = 2
                insert(db, layout["collection_table"], owner)
        values = fk_values(containment, owner) | fk_values(
            ref, {"@set": f"Demo.Api/{target_set}", "Id": 1}
        )
        insert(db, "Part", {"@set": part_scope, "Id": 1, **values})

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            for origin in ("First", "Second"):
                insert(db, "Target", {"@set": f"Demo.Api/{origin}", "Id": 1})
            for origin in ("Roots", "Guests"):
                insert(db, "Root", {"@set": f"Demo.Api/{origin}", "Id": 1})
            write_part(db, "Left", "Roots", "First")
            write_part(db, "Right", "Roots", "Second")
            # A separate root set has no binding and may use either target.
            write_part(db, "Left", "Guests", "Second")
        for side, wrong in (("Left", "Second"), ("Right", "First")):
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
                db.execute(
                    f'UPDATE Part SET {q(set_col)}=? WHERE "@set"=?',
                    (f"Demo.Api/{wrong}", f"opaque-Roots-{side}"),
                )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cast_on_a_complex_collection_owner_rechecks_contained_references() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
        <ComplexType Name="Group">
          <NavigationProperty Name="Parts" Type="Collection(D.Part)" ContainsTarget="true"/>
        </ComplexType>
        <ComplexType Name="Special" BaseType="D.Group"/>
        <EntityType Name="Root">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Groups" Type="Collection(D.Group)" Nullable="false"/>
        </EntityType>
        <EntityType Name="Part">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Ref" Type="D.Target"/>
        </EntityType>
        <EntityType Name="Target">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        </EntityType>
        <EntityContainer Name="Api">
          <EntitySet Name="Roots" EntityType="D.Root">
            <NavigationPropertyBinding Path="Groups/Parts/Ref" Target="Default"/>
            <NavigationPropertyBinding Path="Groups/D.Special/Parts/Ref" Target="Preferred"/>
          </EntitySet>
          <EntitySet Name="Default" EntityType="D.Target"/>
          <EntitySet Name="Preferred" EntityType="D.Target"/>
        </EntityContainer>
      </Schema></DataServices>
    </Edmx>""")
    sql, report = compile_model(model, model.relationships())
    (group,) = report["structured_properties"]
    (layout,) = report["collections"]
    (containment,) = report["containment_targets"]["Demo.Group.Parts"]["locations"]
    ref = relationship(report, "Demo.Part.Ref")
    set_col = next(child for child, parent in ref["sql_columns"] if parent == "@set")
    owner = {layout["owner_columns"][0]: 1, layout["position"]: 2}
    promote = (
        f"UPDATE {q(group['owner_table'])} SET {q(group['type_column'])}='Demo.Special'"
        f" WHERE {q(layout['position'])}=2"
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            for origin in ("Default", "Preferred"):
                insert(db, "Target", {"@set": f"Demo.Api/{origin}", "Id": 1})
            insert(db, "Root", {"Id": 1})
            insert(db, group["owner_table"], owner)
            insert(
                db,
                "Part",
                {
                    "@set": "opaque-part-scope",
                    "Id": 1,
                    **fk_values(containment, owner),
                    **fk_values(ref, {"@set": "Demo.Api/Default", "Id": 1}),
                },
            )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(promote)
        with db:
            db.execute(promote)
            db.execute(f"UPDATE Part SET {q(set_col)}='Demo.Api/Preferred'")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(f"UPDATE Part SET {q(set_col)}='Demo.Api/Default'")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_registering_scalar_containment_rechecks_the_existing_target_set() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
        <ComplexType Name="Details">
          <NavigationProperty Name="Part" Type="D.Part" ContainsTarget="true"/>
        </ComplexType>
        <EntityType Name="Root">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Details" Type="D.Details" Nullable="false"/>
        </EntityType>
        <EntityType Name="Part">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Ref" Type="D.Target"/>
        </EntityType>
        <EntityType Name="Target">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        </EntityType>
        <EntityContainer Name="Api">
          <EntitySet Name="Roots" EntityType="D.Root">
            <NavigationPropertyBinding Path="Details/Part/Ref" Target="Preferred"/>
          </EntitySet>
          <EntitySet Name="Preferred" EntityType="D.Target"/>
          <EntitySet Name="Other" EntityType="D.Target"/>
        </EntityContainer>
      </Schema></DataServices>
    </Edmx>""")
    sql, report = compile_model(model, model.relationships())
    (location,) = report["containment_targets"]["Demo.Details.Part"]["locations"]
    assert location["foreign_key_on"] == "owner"
    part = {"@set": "opaque-part-scope", "Id": 1}
    reference = relationship(report, "Demo.Part.Ref")
    root_fields = fk_values(location, part)
    bind = f"UPDATE Root SET {', '.join(f'{q(col)}=?' for col in root_fields)} WHERE Id=1"
    set_col = next(child for child, parent in reference["sql_columns"] if parent == "@set")
    registry = q(location["scope_binding"]["table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            insert(db, "Root", {"Id": 1})
            for origin in ("Other", "Preferred"):
                insert(db, "Target", {"@set": f"Demo.Api/{origin}", "Id": 1})
            insert(db, "Part", part | fk_values(reference, {"@set": "Demo.Api/Other", "Id": 1}))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), db:
            db.execute(bind, tuple(root_fields.values()))
        assert db.execute(f"SELECT count(*) FROM {registry}").fetchone() == (0,)
        with db:
            db.execute(bind, tuple(root_fields.values()))
            db.execute(f"UPDATE Part SET {q(set_col)}='Demo.Api/Preferred'")
        assert db.execute(f"SELECT count(*) FROM {registry}").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
