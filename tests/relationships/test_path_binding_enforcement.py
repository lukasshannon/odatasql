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
