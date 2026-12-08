"""Expose CSDL openness at the actual locations where payload members are stored."""

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

DOCUMENT = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog" Alias="C">
    <EntityType Name="Listed" BaseType="C.Item" {flag}/>
    <EntityType Name="Item" BaseType="C.Record" OpenType="true">
      <Property Name="Info" Type="C.Envelope"/>
      <Property Name="Details" Type="Collection(C.Detail)" Nullable="false"/>
    </EntityType>
    <EntityType Name="Record"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
    <ComplexType Name="Envelope"><Property Name="Nested" Type="C.Detail"/></ComplexType>
    <ComplexType Name="Detail" BaseType="C.Value" {flag}/>
    <ComplexType Name="Value" OpenType="true"><Property Name="Text" Type="Edm.String"/></ComplexType>
  </Schema></DataServices></Edmx>"""


def compile_xml(xml: str | bytes) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


@pytest.mark.parametrize(
    ("version", "flag", "missing"),
    [
        ("4.0", "", []),
        ("4.01", "", ["Catalog.Detail", "Catalog.Listed"]),
        ("4.01", 'OpenType="true"', []),
    ],
)
def test_open_types_at_entity_nested_object_and_collection_item(
    version: str, flag: str, missing: list[str]
) -> None:
    _, report = compile_xml(DOCUMENT.format(version=version, flag=flag))
    assert {name for name, entity in report["entities"].items() if entity.get("open_type")} == {
        "Catalog.Item",
        "Catalog.Listed",
    }
    assert {
        (entry["owner_table"], entry["property"])
        for entry in report["structured_properties"]
        if entry.get("open_type")
    } == {("Item", "Info/Nested"), ("Item__Details", "value")}
    assert report.get("missing_open_type", []) == missing
    assert (
        report["entities"]["Catalog.Item"]["properties"]["Info/Nested/Text"]["sqlite_type"]
        == "TEXT"
    )
    (collection,) = report["collections"]
    assert collection["columns"]["value/Text"] == "value__Text"


@pytest.mark.parametrize(
    "kind,name,base", [("EntityType", "Listed", "Item"), ("ComplexType", "Detail", "Value")]
)
@pytest.mark.parametrize(
    "value,reason",
    [("false", "cannot close"), ("0", "invalid OpenType"), ("yes", "invalid OpenType")],
)
def test_reject_bad_derived_declarations(
    kind: str, name: str, base: str, value: str, reason: str
) -> None:
    xml = DOCUMENT.format(version="4.01", flag="")
    declaration = f'<{kind} Name="{name}" BaseType="C.{base}"'
    xml = xml.replace(declaration, declaration + f' OpenType="{value}"')
    with pytest.raises(ValueError, match=rf"Catalog\.{name}: .*{reason}"):
        compile_xml(xml)


def test_legacy_open_entity_accepts_xml_boolean_and_ignores_extension_attribute() -> None:
    _, report = compile_xml(
        """<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">
      <DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Old" xmlns:x="urn:vendor">
        <EntityType Name="Root" x:OpenType="true"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Branch" BaseType="Old.Root" OpenType=" 1 "/>
        <EntityType Name="Leaf" BaseType="Old.Branch"/>
      </Schema></DataServices></Edmx>"""
    )
    assert {name for name, entity in report["entities"].items() if entity.get("open_type")} == {
        "Old.Branch",
        "Old.Leaf",
    }
    assert "missing_open_type" not in report
