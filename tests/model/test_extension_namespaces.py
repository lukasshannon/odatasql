"""Check that relational recipes only map declarations in the schema's XML namespace."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.inspect import inspect_metadata
from odatasql.schema.namespaces import LEGACY, MODERN
from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html


def artifacts(model: Model) -> tuple[str, MappingReport, str]:
    """Render the SQL, property index, and HTML from the compiled model."""
    sql, mapping = compile_model(model, model.relationships())
    # Only the original XML inventory should differ when adding extension elements.
    mapping.pop("source")
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        return sql, mapping, schema_html(db, model, mapping)


@pytest.mark.parametrize(
    ("wrapper", "edm"),
    [
        (MODERN + "edmx", MODERN + "edm"),
        (LEGACY + "2007/06/edmx", LEGACY + "2009/11/edm"),
    ],
)
@pytest.mark.parametrize(
    ("location", "extension"),
    [
        ("schema", '<x:EntityType Name="Parcel"/>'),
        ("schema", '<x:EntityContainer Name="Phantom"/>'),
        ("key", '<x:PropertyRef Name="Extra"/>'),
        ("complex", '<Property xmlns="" Name="Extra" Type="Edm.String"/>'),
        (
            "complex",
            '<p:Property xmlns:p="http://schemas.microsoft.com/ado/2008/09/edm" Name="Extra" Type="Edm.String"/>',
        ),
        ("entity", '<x:Property Name="Extra" Type="Edm.Int32"/>'),
        ("entity", '<x:NavigationProperty Name="Extra" Type="Sample.Parcel"/>'),
        ("complex", '<x:Property Name="Extra" Type="Collection(Edm.String)"/>'),
        ("unused", '<x:NavigationProperty Name="Extra" Type="Sample.Parcel"/>'),
        ("scalar", '<x:Annotation Term="Semantics.FixedLength" Bool="true"/>'),
        ("envelope", '<x:Schema Namespace="Other"><x:EntityType Name="Extra"/></x:Schema>'),
    ],
)
def test_foreign_name_does_not_change_recipe(
    wrapper: str, edm: str, location: str, extension: str
) -> None:
    """Reuse CSDL local names in extension elements on both envelope versions."""
    xml = f"""<Edmx xmlns="{wrapper}" xmlns:x="urn:example:extension"><DataServices>
        <Schema xmlns="{edm}" Namespace="Sample">
          <ComplexType Name="Detail"><Property Name="Code" Type="Edm.String" MaxLength="5">
            <!--scalar--></Property><!--complex--></ComplexType>
          <ComplexType Name="Unused"><!--unused--></ComplexType>
          <EntityType Name="Parcel"><Key><PropertyRef Name="Id"/><!--key--></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
            <Property Name="Info" Type="Sample.Detail"/>
            <Property Name="Items" Type="Collection(Sample.Detail)"/><!--entity-->
          </EntityType><!--schema-->
        </Schema><!--envelope--></DataServices></Edmx>"""
    expected = artifacts(Model(xml))
    extended = xml.replace(f"<!--{location}-->", extension)
    assert artifacts(Model(extended)) == expected
    assert inspect_metadata(extended, name="Extra") == inspect_metadata(xml, name="Extra")


def test_foreign_reference_content_does_not_create_type_dependencies() -> None:
    """Link a referenced complex type even when an extension reuses its name."""
    wrapper = MODERN + "edmx"
    edm = MODERN + "edm"
    entry = f"""<Edmx xmlns="{wrapper}"><Reference Uri="types.xml"><Include Namespace="Types"/></Reference>
        <DataServices><Schema xmlns="{edm}" Namespace="Main"><EntityType Name="Box">
          <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Details" Type="Types.Detail"/>
        </EntityType></Schema></DataServices></Edmx>"""
    types = f"""<Edmx xmlns="{wrapper}" xmlns:x="urn:example:extension"><DataServices>
        <Schema xmlns="{edm}" Namespace="Types"><ComplexType Name="Detail">
          <Property Name="Size" Type="Edm.Int32"/><!--member-->
        </ComplexType><!--schema--></Schema></DataServices></Edmx>"""
    expected = artifacts(Model(entry, references={"types.xml": types}))
    extended = types.replace("<!--schema-->", '<x:ComplexType Name="Detail"/>').replace(
        "<!--member-->", '<x:Example><Property Name="Hint" Type="Unknown.Hint"/></x:Example>'
    )
    assert artifacts(Model(entry, references={"types.xml": extended})) == expected


def test_extension_cannot_change_collection_values_or_delete_behavior() -> None:
    """Write collection items and verify a foreign delete annotation cannot activate a cascade."""
    model = Model(f"""<Edmx xmlns="{MODERN}edmx" xmlns:x="urn:example:extension"><DataServices>
      <Schema xmlns="{MODERN}edm" Namespace="Sample">
        <ComplexType Name="Detail">
          <Property Name="Code" Type="Edm.String" MaxLength="4" Nullable="false">
            <x:Annotation Term="Semantics.FixedLength" Bool="true"/>
          </Property>
        </ComplexType>
        <EntityType Name="Parcel"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Items" Type="Collection(Sample.Detail)" Nullable="false"/>
        </EntityType>
        <EntityType Name="Label"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="ParcelId" Type="Edm.Int32"/>
          <NavigationProperty Name="Parcel" Type="Sample.Parcel">
            <ReferentialConstraint Property="ParcelId" ReferencedProperty="Id"/>
            <x:ReferentialConstraint Property="Extra" ReferencedProperty="Other"/>
            <x:OnDelete Action="Cascade"/>
          </NavigationProperty>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Parcel VALUES (1)")
        db.execute("INSERT INTO Label VALUES (10,1)")
        db.execute("INSERT INTO Parcel__Items VALUES (1,0,'a')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Parcel__Items VALUES (1,1,'abcde')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Label VALUES (11,99)")
        db.execute("DELETE FROM Label WHERE Id=10")
        assert db.execute("SELECT * FROM Parcel__Items").fetchall() == [(1, 0, "a")]


def test_extension_elements_do_not_change_order_or_enforced_annotations() -> None:
    """Foreign XML inside annotation expressions must preserve ordering and constraints."""
    xml = f"""<Edmx xmlns="{MODERN}edmx" Version="4.01" xmlns:x="urn:example:extension">
      <DataServices><Schema xmlns="{MODERN}edm" Namespace="Demo">
        <EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Code" Type="Edm.String">
            <Annotation Term="Org.OData.Validation.V1.AllowedValues"><Collection><!--extra--><Record>
              <!--extra--><PropertyValue Property="Value"><String>o<!--extra-->k</String></PropertyValue>
            </Record></Collection></Annotation>
          </Property>
          <Property Name="Tags" Type="Collection(Edm.String)">
            <Annotation Term="Org.OData.Core.V1.Ordered"><!--extra--><Bool>tr<!--extra-->ue</Bool></Annotation>
          </Property>
          <Annotation Term="Org.OData.Core.V1.AlternateKeys"><Collection><!--extra--><Record>
            <PropertyValue Property="Key"><Collection><Record>
              <PropertyValue Property="Name"><PropertyPath>Co<!--extra-->de</PropertyPath></PropertyValue>
            </Record></Collection></PropertyValue>
          </Record></Collection></Annotation>
        </EntityType><EntityContainer Name="Service"><EntitySet Name="Things" EntityType="Demo.Thing"/></EntityContainer>
      </Schema></DataServices></Edmx>"""
    expected = artifacts(Model(xml))
    sql, mapping, html = artifacts(
        Model(xml.replace("<!--extra-->", "<x:Record>ignored</x:Record>"))
    )
    assert (sql, mapping, html) == expected
    assert mapping["collections"][0]["order"]["ordered"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = """INSERT INTO Thing(Id, Code, "@set") VALUES (?, ?, 'Demo.Service/Things')"""
        db.execute(insert, (1, "ok"))
        for code in ("other", "ok"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (2, code))
