"""Exercise delete actions when two independent navigations share a dependent property."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport, SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def recipe(
    action: str,
    scoped: bool,
    *,
    default: bool = True,
    reverse: bool = False,
    all_shared: bool = False,
) -> tuple[str, MappingReport]:
    def principal(name: str) -> str:
        delete = f'<OnDelete Action="{action}"/>' if name == "Bin" else ""
        return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Zone"/><PropertyRef Name="Code"/></Key>
          <Property Name="Zone" Type="Edm.String" Nullable="false"/>
          <Property Name="Code" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Parcels" Type="Collection(S.Parcel)" Partner="{name}">{delete}</NavigationProperty>
        </EntityType>"""

    def navigation(name: str) -> str:
        field = "BinCode" if all_shared else name + "Code"
        return f"""<NavigationProperty Name="{name}" Type="S.{name}" Partner="Parcels">
          <ReferentialConstraint Property="Zone" ReferencedProperty="Zone"/>
          <ReferentialConstraint Property="{field}" ReferencedProperty="Code"/>
        </NavigationProperty>"""

    parents = ("Depot", "Bin") if reverse else ("Bin", "Depot")
    sets = (
        """<EntityContainer Name="Service"><EntitySet Name="Current" EntityType="S.Bin"/>
              <EntitySet Name="Archive" EntityType="S.Bin"/></EntityContainer>"""
        if scoped
        else ""
    )
    attr = ' DefaultValue="7"' if default else ""
    document = f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Store" Alias="S">
      {''.join(principal(name) for name in parents)}
      <EntityType Name="Parcel"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Zone" Type="Edm.String" DefaultValue="West"/>
        <Property Name="BinCode" Type="Edm.Int32"{attr}/><Property Name="DepotCode" Type="Edm.Int32"/>
        {''.join(navigation(name) for name in parents)}
      </EntityType>{sets}</Schema></DataServices></Edmx>"""
    model = Model(document)
    return compile_model(model, model.relationships())


def insert(db: sqlite3.Connection, table: str, values: Mapping[str, SQLiteValue]) -> None:
    names = ",".join(map(q, values))
    db.execute(
        f"INSERT INTO {q(table)}({names}) VALUES ({','.join('?' for _ in values)})",
        tuple(values.values()),
    )


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("action", "default", "after"),
    [
        ("SetNull", True, None),
        ("SetDefault", True, 7),
        ("SetDefault", False, None),
    ],
)
def test_deleting_one_parent_preserves_the_other_reference(
    scoped: bool, reverse: bool, action: str, default: bool, after: int | None
) -> None:
    sql, report = recipe(action, scoped, reverse=reverse, default=default)
    relation = next(row for row in report["relationships"] if row["principal"] == "Store.Bin")
    assert relation["shared_dependent_properties"] == ["Zone"]
    scope = {"@set": "Store.Service/Archive"} if scoped else {}
    fields = {parent: child for child, parent in relation["sql_columns"]}
    target_scope = {fields["@set"]: scope["@set"]} if scoped else {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Depot VALUES ('East',3)")
        insert(db, "Bin", {"Zone": "East", "Code": 1, **scope})
        insert(
            db, "Parcel", {"Id": 1, "Zone": "East", "BinCode": 1, "DepotCode": 3, **target_scope}
        )
        if scoped:
            insert(db, "Bin", {"Zone": "East", "Code": 1, "@set": "Store.Service/Current"})
            insert(
                db,
                "Parcel",
                {
                    "Id": 2,
                    "Zone": "East",
                    "BinCode": 1,
                    "DepotCode": 3,
                    fields["@set"]: "Store.Service/Current",
                },
            )
        delete = "DELETE FROM Bin WHERE Zone='East' AND Code=1"
        if scoped:
            delete += """ AND "@set"='Store.Service/Archive'"""
        if after is not None:
            # A failed reset rolls back the deletion and every affected row.
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(delete)
            assert db.execute("SELECT Zone,BinCode FROM Parcel WHERE Id=1").fetchone() == (
                "East",
                1,
            )
            insert(db, "Bin", {"Zone": "East", "Code": after, **scope})
        db.execute(delete)
        row = db.execute("""SELECT p.Zone,p.BinCode,p.DepotCode FROM Parcel p
          JOIN Depot d ON d.Zone=p.Zone AND d.Code=p.DepotCode WHERE p.Id=1""").fetchone()
        assert row == ("East", after, 3)
        if scoped:
            column = q(fields["@set"])
            assert db.execute(f"SELECT {column} FROM Parcel WHERE Id=1").fetchone() == (
                scope["@set"] if after is not None else None,
            )
            assert db.execute("SELECT BinCode FROM Parcel WHERE Id=2").fetchone() == (1,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Parcel SET Zone=NULL WHERE Id=1")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
def test_all_shared_fields_protect_an_existing_second_relationship(action: str) -> None:
    sql, _ = recipe(action, False, all_shared=True)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Depot VALUES ('East',1)")
        db.execute("INSERT INTO Bin VALUES ('East',1)")
        db.execute("INSERT INTO Parcel(Id,Zone,BinCode) VALUES (1,'East',1)")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("DELETE FROM Bin")
        assert db.execute("SELECT Zone,BinCode FROM Parcel").fetchone() == ("East", 1)


def test_reset_preserves_a_field_used_as_principal_by_another_navigation() -> None:
    document = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Store">
        <EntityType Name="Catalog"><Key><PropertyRef Name="Zone"/><PropertyRef Name="Code"/></Key>
          <Property Name="Zone" Type="Edm.String" Nullable="false"/>
          <Property Name="Code" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Offices" Type="Collection(Store.Office)" Partner="Catalog">
            <OnDelete Action="SetDefault"/></NavigationProperty>
        </EntityType>
        <EntityType Name="Office"><Key><PropertyRef Name="Zone"/></Key>
          <Property Name="Zone" Type="Edm.String" Nullable="false" DefaultValue="West"/>
          <Property Name="Code" Type="Edm.Int32" Nullable="false" DefaultValue="7"/>
          <NavigationProperty Name="Catalog" Type="Store.Catalog" Partner="Offices" Nullable="false">
            <ReferentialConstraint Property="Zone" ReferencedProperty="Zone"/>
            <ReferentialConstraint Property="Code" ReferencedProperty="Code"/></NavigationProperty>
        </EntityType>
        <EntityType Name="Desk"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Zone" Type="Edm.String"/>
          <NavigationProperty Name="Office" Type="Store.Office">
            <ReferentialConstraint Property="Zone" ReferencedProperty="Zone"/></NavigationProperty>
        </EntityType></Schema></DataServices></Edmx>"""
    model = Model(document)
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Catalog VALUES ('East',1),('East',7)")
        db.execute("INSERT INTO Office VALUES ('East',1)")
        db.execute("INSERT INTO Desk VALUES (11,'East')")
        db.execute("DELETE FROM Catalog WHERE Code=1")
        assert db.execute(
            "SELECT Office.Zone,Office.Code FROM Office JOIN Desk USING(Zone)"
        ).fetchone() == ("East", 7)


@pytest.mark.parametrize("table", ["Node", "oLd", "New"])
def test_self_referencing_delete_resets_only_surviving_rows(table: str) -> None:
    document = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Tree">
        <EntityType Name="Node"><Key><PropertyRef Name="Zone"/><PropertyRef Name="Id"/></Key>
          <Property Name="Zone" Type="Edm.String" Nullable="false"/>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="ParentZone" Type="Edm.String"/><Property Name="ParentId" Type="Edm.Int32"/>
          <NavigationProperty Name="Parent" Type="Tree.Node" Partner="Children">
            <ReferentialConstraint Property="ParentZone" ReferencedProperty="Zone"/>
            <ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/></NavigationProperty>
          <NavigationProperty Name="Children" Type="Collection(Tree.Node)" Partner="Parent">
            <OnDelete Action="SetNull"/></NavigationProperty>
          <NavigationProperty Name="Area" Type="Tree.Area">
            <ReferentialConstraint Property="ParentZone" ReferencedProperty="Name"/></NavigationProperty>
        </EntityType>
        <EntityType Name="Area"><Key><PropertyRef Name="Name"/></Key>
          <Property Name="Name" Type="Edm.String" Nullable="false"/>
        </EntityType></Schema></DataServices></Edmx>"""
    model = Model(document.replace("Node", table))
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executescript(
            f"""CREATE TABLE updates(Id INTEGER);
          CREATE TRIGGER watch AFTER UPDATE ON {q(table)} BEGIN INSERT INTO updates VALUES(NEW.Id); END;"""
        )
        db.execute("INSERT INTO Area VALUES ('East'),('West')")
        db.execute(
            f"INSERT INTO {q(table)} VALUES ('East',1,'East',1),('East',2,'East',1),('West',1,'West',1)"
        )
        db.execute(f"DELETE FROM {q(table)} WHERE Zone='East' AND Id=1")
        assert db.execute(f"SELECT * FROM {q(table)} ORDER BY Zone").fetchall() == [
            ("East", 2, "East", None),
            ("West", 1, "West", 1),
        ]
        assert db.execute("SELECT * FROM updates").fetchall() == [(2,)]
