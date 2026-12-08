"""Store and relate OData entities whose declared type has no OData key."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def recipe(schema: str, version: str = "4.01") -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Fleet" Alias="F">
        {schema}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())


DEVICE = """<EntityType Name="Device"><Property Name="Name" Type="Edm.String"/>
    <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/></EntityType>
    <EntityType Name="Monitor" BaseType="F.Device"><Property Name="Reading" Type="Edm.Int32"/></EntityType>"""


def test_keyless_identity_survives_navigation_singleton_and_owned_collections() -> None:
    sql, report = recipe(DEVICE + """<EntityType Name="Panel"><Key><PropertyRef Name="Num"/></Key>
        <Property Name="Num" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Active" Type="F.Device"/></EntityType>
        <EntityContainer Name="Svc"><Singleton Name="Current" Type="F.Monitor"/>
          <EntitySet Name="Panels" EntityType="F.Panel"/></EntityContainer>""")
    for typ in ("Fleet.Device", "Fleet.Monitor"):
        info = report["entities"][typ]
        assert info["key"] == []
        assert info["local_identity_column"] == "@id"
        assert "@id" not in info["properties"]
    assert report["entities"]["Fleet.Monitor"]["write_tables"] == ["Device", "Monitor"]
    source, parent = report["relationships"][0]["sql_columns"][0]
    assert parent == "@id"
    binding = report["entity_containers"]["Fleet.Svc"]["resources"]["Current"]["singleton_binding"]
    selection = q(binding["table"])
    target = q(binding["key_columns"][0][0])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for invalid in (None, ""):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute('INSERT INTO Device("@id") VALUES (?)', (invalid,))
        db.execute(
            """INSERT INTO Device("@id", Name) VALUES ('Current','sensor'),('Panels(1)/Active','sensor')"""
        )
        db.execute("""INSERT INTO Monitor("@id", Reading) VALUES ('Current',42)""")
        db.execute(f"INSERT INTO {selection}({target}) VALUES ('Current')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE {selection} SET {target}='Panels(1)/Active'")
        db.execute(f"INSERT INTO Panel(Num,{q(source)}) VALUES (1,'Panels(1)/Active')")
        db.execute(
            """INSERT INTO Device__Tags("owner__@id",ordinal,value) VALUES ('Current',0,'primary')"""
        )
        assert db.execute(
            f'SELECT Reading FROM {selection} s JOIN Monitor m ON s.{target}=m."@id"'
        ).fetchone() == (42,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Device WHERE Name='sensor'")
        db.execute(f"DELETE FROM {selection}")
        db.execute("""DELETE FROM Device WHERE "@id"='Current'""")
        assert db.execute("SELECT count(*) FROM Device__Tags").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM Monitor").fetchone() == (0,)
        assert db.execute(f"SELECT {q(source)} FROM Panel").fetchone() == ("Panels(1)/Active",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("version", ["4.0", "4.01"])
def test_key_can_first_be_declared_below_an_abstract_keyless_base(version: str) -> None:
    sql, report = recipe(
        """<ComplexType Name="Info"><Property Name="Code" Type="Edm.Decimal" Nullable="false"/></ComplexType>
        <EntityType Name="Record" Abstract="true"><Property Name="Origin" Type="F.Info" Nullable="false"/></EntityType>
        <EntityType Name="Document" BaseType="F.Record" Abstract="true"/>
        <EntityType Name="Page" BaseType="F.Document"><Key><PropertyRef Name="Origin/Code" Alias="Series"/>
          <PropertyRef Name="Local/Code" Alias="Leaf"/></Key><Property Name="Local" Type="F.Info" Nullable="false"/></EntityType>
        <EntityType Name="Cover" BaseType="F.Document"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="ColorPage" BaseType="F.Page"/>
        <EntityContainer Name="Svc"><EntitySet Name="Pages" EntityType="F.Page"/>
          <EntitySet Name="Covers" EntityType="F.Cover"/></EntityContainer>""",
        version,
    )
    page = report["entities"]["Fleet.Page"]
    assert page["key"] == ["Origin/Code", "Local/Code"] and page["local_identity_column"] == "@id"
    assert report["entities"]["Fleet.ColorPage"]["key"] == page["key"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        origin = "Fleet.Svc/Pages"
        db.executemany(
            'INSERT INTO Record("@set","@id",Origin__Code) VALUES (?,?,?)',
            [(origin, "row-a", "23"), (origin, "row-b", "24")],
        )
        db.executemany(
            'INSERT INTO Document("@set","@id") VALUES (?,?)',
            [(origin, "row-a"), (origin, "row-b")],
        )
        put = 'INSERT INTO Page("@set","@id",Series,Leaf) VALUES (?,?,?,?)'
        for row, series in (("missing", "23"), ("row-a", "24")):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(put, (origin, row, series, "1"))
        db.execute(put, (origin, "row-a", "23", "1"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(put, (origin, "row-a", "23", "2"))
        db.execute('INSERT INTO ColorPage("@set",Series,Leaf) VALUES (?,?,?)', (origin, "23", "1"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("""UPDATE Record SET Origin__Code='25' WHERE "@id"='row-a'""")
        db.execute("""DELETE FROM Record WHERE "@id"='row-a'""")
        for table in ("Page", "ColorPage"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        db.execute(put, (origin, "row-b", "24", "1"))
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("version", "extra", "error"),
    [
        ("4.0", "", "primary key"),
        (
            "4.01",
            '<EntityContainer Name="Svc"><EntitySet Name="All" EntityType="F.Monitor"/></EntityContainer>',
            "Svc/All: EntitySet requires an OData key",
        ),
        (
            "4.01",
            '<EntityType Name="Rack"><NavigationProperty Name="Members" Type="Collection(F.Device)" '
            'ContainsTarget="true"/></EntityType>',
            "Rack.Members: navigation requires an OData key",
        ),
        (
            "4.01",
            '<EntityType Name="Rack"><NavigationProperty Name="Member" Type="F.Device"><ReferentialConstraint '
            'Property="@id" ReferencedProperty="@id"/></NavigationProperty></EntityType>',
            "unresolved constraint property",
        ),
    ],
)
def test_require_declared_keys_where_csdl_demands_them(
    version: str, extra: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        recipe(DEVICE + extra, version)


@pytest.mark.parametrize("resource", ["singleton", "navigation"])
def test_old_document_cannot_address_keyless_type_from_a_newer_document(resource: str) -> None:
    use = (
        '<EntityContainer Name="Svc"><Singleton Name="Desk" Type="D.Device"/></EntityContainer>'
        if resource == "singleton"
        else '<EntityType Name="Room"><Key><PropertyRef Name="Number"/></Key>'
        '<Property Name="Number" Type="Edm.Int32" Nullable="false"/>'
        '<NavigationProperty Name="Desk" Type="D.Device"/></EntityType>'
    )
    entry = f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.0">
        <Reference Uri="devices.xml"><Include Namespace="Devices" Alias="D"/></Reference><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Store">{use}</Schema></DataServices></Edmx>"""
    types = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Devices">
        <EntityType Name="Device"><Property Name="Label" Type="Edm.String"/></EntityType></Schema></DataServices></Edmx>"""
    uri = "https://example.test/"
    for version in ("4.0", "4.01"):
        model = Model(
            entry.replace('Version="4.0"', f'Version="{version}"'),
            metadata_uri=uri + "$metadata",
            references={uri + "devices.xml": types},
        )
        if version == "4.0":
            with pytest.raises(ValueError, match="requires an OData key on Devices.Device"):
                compile_model(model, model.relationships())
        else:
            _, report = compile_model(model, model.relationships())
            assert report["entities"]["Devices.Device"]["key"] == []
