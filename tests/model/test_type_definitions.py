"""Exercise CSDL facet domains before complex properties and collections are laid out."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.csdl import TypeDefinition
from odatasql.edm import Decimal, PrimitiveType
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html


def document(
    types: str = "", properties: str = "", version: str = "4.01", references: str = ""
) -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">{references}
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog" Alias="C">
      {types}<EntityType Name="Item" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
      </Schema></DataServices></Edmx>"""


def test_named_decimal_retains_facets_for_inline_values_and_nullable_collection_items() -> None:
    model = Model(
        document(
            '<TypeDefinition Name="Amount" UnderlyingType="Edm.Decimal" Precision="4"/>',
            '<Property Name="Price" Type="C.Amount" Scale="2"/>'
            '<Property Name="Prices" Type="Collection(C.Amount)" Scale="3" Nullable="true"/>',
        )
    )
    definition = model.type_definitions["Catalog.Amount"]
    assert isinstance(definition, TypeDefinition) and definition.underlying_type is Decimal
    sql, report = compile_model(model, [])
    assert report["type_definitions"]["Catalog.Amount"] == {
        "underlying_type": "Edm.Decimal",
        "facets": {"Precision": "4"},
        "columns": [
            {"table": "Item", "column": "Price"},
            {"table": "Item__Prices", "column": "value"},
        ],
    }
    price = report["entities"]["Catalog.Item"]["properties"]["Price"]
    item = report["collections"][0]["item_properties"]["value"]
    for field, scale in ((price, "2"), (item, "3")):
        assert field["type_definition"] == "Catalog.Amount"
        assert field["underlying_type"] == "Edm.Decimal"
        assert field["value_facets"] == {"Precision": "4", "Scale": scale}
        assert "Precision" not in field["facets"]
    assert definition.facets == {"Precision": "4"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
        assert "Scale=2 · Underlying type Edm.Decimal · From Catalog.Amount: Precision=4" in html
        assert "Scale=3 · Underlying type Edm.Decimal · From Catalog.Amount: Precision=4" in html
        db.execute("INSERT INTO Item VALUES(1,'99.99')")
        db.execute("INSERT INTO Item__Prices VALUES(1,0,'9.999'),(1,1,NULL)")
        for statement in [
            "UPDATE Item SET Price='100.00'",
            "UPDATE Item__Prices SET value='99.999'",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)


def test_named_decimal_reports_default_scale_used_for_sqlite_writes() -> None:
    model = Model(
        document(
            '<TypeDefinition Name="Whole" UnderlyingType="Edm.Decimal" Precision="3"/>',
            '<Property Name="Count" Type="C.Whole"/>',
        )
    )
    sql, report = compile_model(model, [])
    field = report["entities"]["Catalog.Item"]["properties"]["Count"]
    assert field["value_facets"] == {"Precision": "3", "Scale": "0"}
    assert "Scale" not in field["facets"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (1, '999')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Count='1.2'")


def test_html_identifies_underlying_type_for_a_facetless_alias() -> None:
    """Expose the primitive behind a named type for both scalar and collection values."""
    model = Model(
        document(
            '<TypeDefinition Name="Identifier" UnderlyingType="Edm.Guid"/>',
            '<Property Name="ExternalId" Type="C.Identifier"/>'
            '<Property Name="PreviousIds" Type="Collection(C.Identifier)"/>',
        )
    )
    sql, report = compile_model(model, [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
    assert "C.Identifier · Underlying type Edm.Guid" in html
    assert "Collection(C.Identifier) · Underlying type Edm.Guid" in html


@pytest.mark.parametrize(
    ("typ", "facet"),
    [
        ("C.Status", 'Scale="1"'),
        ("Collection(C.Status)", 'Precision="2"'),
        ("Edm.Int32", 'SRID="0"'),
        ("Edm.Double", 'Precision="2"'),
        ("Edm.GeometryPoint", 'Unicode="true"'),
        ("Edm.String", 'Scale="variable"'),
        ("C.Outer", 'MaxLength="4"'),
        ("Collection(C.Outer)", 'Unicode="true"'),
        ("C.Label", 'SRID="0"'),
    ],
)
def test_property_error_identifies_original_owner_and_type(typ: str, facet: str) -> None:
    types = """<EnumType Name="Status"><Member Name="Ready"/></EnumType><ComplexType Name="Outer"/>
      <TypeDefinition Name="Label" UnderlyingType="Edm.String"/>
      <ComplexType Name="Unused"><Property Name="Value" Type="TYPE" FACET/></ComplexType>"""
    xml = document(types.replace("TYPE", typ).replace("FACET", facet))
    with pytest.raises(
        ValueError, match=f"Catalog.Unused/Value: {facet.split('=')[0]} is not applicable"
    ):
        compile_model(Model(xml), [])


@pytest.mark.parametrize(
    "underlying", ["C.Other", "Collection(Edm.Int32)", "Edm.Untyped", "Edm.Unknown"]
)
def test_unused_named_type_requires_a_primitive_underlying_type(underlying: str) -> None:
    xml = document(
        '<TypeDefinition Name="Other" UnderlyingType="Edm.Int32"/>'
        f'<TypeDefinition Name="Invalid" UnderlyingType="{underlying}"/>'
    )
    with pytest.raises(ValueError, match="Invalid: invalid type definition underlying type"):
        Model(xml)


def test_abstract_underlying_type_is_versioned_and_retains_no_numeric_facets() -> None:
    declaration = (
        '<TypeDefinition Name="AnyScalar" UnderlyingType="Edm.PrimitiveType" Precision="2"/>'
    )
    with pytest.raises(ValueError, match="Edm.PrimitiveType"):
        Model(document(declaration, version="4.0"))
    model = Model(document(declaration))
    assert model.type_definitions["Catalog.AnyScalar"].underlying_type is PrimitiveType
    _, report = compile_model(model, [])
    assert report["type_definitions"]["Catalog.AnyScalar"] == {
        "underlying_type": "Edm.PrimitiveType",
        "facets": {},
        "columns": [],
    }
    with pytest.raises(ValueError, match="unsupported property type C.AnyScalar"):
        compile_model(
            Model(document(declaration, '<Property Name="Value" Type="C.AnyScalar"/>')), []
        )


@pytest.mark.parametrize("typ", ["Edm.Stream", "C.Content"])
def test_stream_alias_is_valid_for_a_single_field_and_rejected_in_collections(typ: str) -> None:
    types = '<TypeDefinition Name="Content" UnderlyingType="Edm.Stream" MaxLength="3"/>'
    sql, _ = compile_model(Model(document(types, '<Property Name="Data" Type="C.Content"/>')), [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (1,X'010203')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Data=X'01020304'")
    with pytest.raises(ValueError, match="Catalog.Item/Data: a collection cannot contain"):
        compile_model(
            Model(document(types, f'<Property Name="Data" Type="Collection({typ})"/>')), []
        )
    with pytest.raises(ValueError, match="Catalog.Item/Data: a collection cannot contain"):
        projected_type = typ.replace("C.", "Catalog.")
        compile_model(
            Model(document(types)),
            [],
            open_properties=[("Catalog.Item", "Data", f"Collection({projected_type})")],
        )


@pytest.mark.parametrize("entry_version,domain_version", [("4.0", "4.01"), ("4.01", "4.0")])
def test_floating_scale_uses_its_declaring_documents_version(
    entry_version: str, domain_version: str
) -> None:
    reference = '<Reference Uri="types.xml"><Include Namespace="Domain" Alias="D"/></Reference>'
    domain = document(
        '<TypeDefinition Name="Num" UnderlyingType="Edm.Decimal" Scale="FLOATING"/>',
        version=domain_version,
    ).replace('Namespace="Catalog"', 'Namespace="Domain"')
    metadata = document(
        properties='<Property Name="Amount" Type="D.Num"/>',
        version=entry_version,
        references=reference,
    )
    if domain_version == "4.0":
        with pytest.raises(ValueError, match="Num: floating Scale requires OData 4.01"):
            Model(metadata, references={"types.xml": domain})
    else:
        _, report = compile_model(Model(metadata, references={"types.xml": domain}), [])
        assert report["type_definitions"]["Domain.Num"]["facets"]["Scale"] == "FLOATING"


def test_invalid_facets_on_a_definition_and_a_direct_decimal_property() -> None:
    with pytest.raises(ValueError, match="Code: SRID is not applicable to Edm.Int32"):
        Model(document('<TypeDefinition Name="Code" UnderlyingType="Edm.Int32" SRID="1"/>'))
    for typ in ("Edm.Decimal", "C.Num"):
        xml = document(
            '<TypeDefinition Name="Num" UnderlyingType="Edm.Decimal"/>',
            f'<Property Name="Amount" Type="{typ}" Scale="floating"/>',
            version="4.0",
        )
        with pytest.raises(ValueError, match="Catalog.Item/Amount: floating Scale"):
            compile_model(Model(xml), [])


@pytest.mark.parametrize(("facet", "value"), [("MaxLength", "40"), ("Unicode", "false")])
def test_guid_definition_rejects_string_facets_at_declaration(facet: str, value: str) -> None:
    definition = f'<TypeDefinition Name="Identifier" UnderlyingType="Edm.Guid" {facet}="{value}"/>'
    with pytest.raises(ValueError, match=f"{facet} is not applicable to Edm.Guid"):
        compile_model(Model(document(definition)), [])


@pytest.mark.parametrize(
    "facets", ['Precision="0"', 'Scale="-1"', 'Scale="other"', 'Precision="2" Scale="3"']
)
def test_unused_decimal_domain_validates_its_declared_facets(facets: str) -> None:
    typedef = f'<TypeDefinition Name="Amount" UnderlyingType="Edm.Decimal" {facets}/>'
    with pytest.raises(ValueError, match="Amount: .*([Ss]cale|[Pp]recision)"):
        Model(document(typedef))


def test_unused_complex_property_validates_combined_decimal_facets() -> None:
    types = """<TypeDefinition Name="Amount" UnderlyingType="Edm.Decimal" Scale="3"/>
      <ComplexType Name="Price"><Property Name="Value" Type="C.Amount" Precision="2"/></ComplexType>"""
    with pytest.raises(ValueError, match="Catalog.Price/Value: Decimal Scale exceeds Precision"):
        compile_model(Model(document(types)), [])


@pytest.mark.parametrize(
    ("primitive", "facet", "value"),
    [
        ("TimeOfDay", "Precision", "13"),
        ("DateTimeOffset", "Precision", "-1"),
        ("Duration", "Precision", "1.5"),
        ("GeographyPoint", "SRID", "-1"),
        ("GeometryPolygon", "SRID", "unknown"),
        ("Binary", "MaxLength", "-1"),
        ("Stream", "MaxLength", "3.5"),
        ("String", "MaxLength", "many"),
        ("String", "Unicode", "maybe"),
    ],
)
@pytest.mark.parametrize("named", [True, False], ids=["named-domain", "unused-complex-property"])
def test_unused_primitive_domains_validate_their_facets(
    primitive: str, facet: str, value: str, named: bool
) -> None:
    attributes = f'"Edm.{primitive}" {facet}="{value}"'
    if named:
        types = f'<TypeDefinition Name="Domain" UnderlyingType={attributes}/>'
        location = "Domain"
    else:
        types = (
            f'<ComplexType Name="Detail"><Property Name="Value" Type={attributes}/></ComplexType>'
        )
        location = "Catalog.Detail/Value"
    with pytest.raises(ValueError, match=rf"{location}: Invalid (?:Edm[.]{primitive} )?{facet}"):
        compile_model(Model(document(types)), [])


@pytest.mark.parametrize(
    ("primitive", "facet", "allowed", "rejected"),
    [
        ("String", "MaxLength", "AB", "ABC"),
        ("Binary", "MaxLength", b"AB", b"ABC"),
        ("Decimal", "Precision", "12", "123"),
        ("Decimal", "Scale", "1.23", "1.234"),
    ],
)
def test_zero_padded_integer_facets_enforce_their_numeric_limit(
    primitive: str, facet: str, allowed: str | bytes, rejected: str | bytes
) -> None:
    padded = "+" + "0" * 5000 + "2"
    types = f'<TypeDefinition Name="Limited" UnderlyingType="Edm.{primitive}" {facet}="{padded}"/>'
    model = Model(document(types, '<Property Name="Value" Type="C.Limited"/>'))
    sql, _ = compile_model(model, [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item(Id,Value) VALUES (1,?)", (allowed,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Item SET Value=?", (rejected,))
