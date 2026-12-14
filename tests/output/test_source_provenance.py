"""Offline source fidelity, codec descriptions and frozen pre-provenance SQL digests."""

import hashlib
import json
from pathlib import Path

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.recipe import compile_recipe

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
MODERN = "http://docs.oasis-open.org/odata/ns/"
LEGACY = "http://schemas.microsoft.com/ado/"
CUSTOM = LEGACY + "2013/11/edm/customannotation"
GEN = LEGACY + "2009/02/edm/annotation"


@pytest.mark.parametrize(
    ("example", "digest"),
    [
        ("catalog-v3", "c4b3eb51f898ed73d052dfd9abf721c8b329f481d8f03207d8614eb84cabc16f"),
        ("catalog-v4", "95a27fee020eb55515cc5735a87da0347c9182e527c9d14fcfb9416fabe1d2ec"),
        ("message-severity", "1aa937251b57bcef47293b050473889b28867dbe2fddc9fc74c412d4f200ae7b"),
        ("recursive-outline", "7f82d84a4fadaee96b04105cb3573b451c13a14b8274c37ecfbf5e2b5c1a78d1"),
    ],
)
def test_legacy_sql_bytes(example: str, digest: str, tmp_path: Path) -> None:
    """Freeze the four recipes produced by 5073091 before adding source descriptions."""
    folder = EXAMPLES / example
    refs = [("Severity.xml", str(folder / "Severity.xml"))] if example == "message-severity" else []
    report = compile_recipe(folder / "metadata.edmx", tmp_path / "out", references_from_files=refs)
    assert hashlib.sha256((tmp_path / "out/schema.sql").read_bytes()).hexdigest() == digest
    assert len(report["source"]["documents"]) == 1 + len(refs)


def node_for(source: dict, path: str, kind: str) -> dict:
    """Follow the same zero-based references as a mapping consumer."""
    for ref in source["targets"][path]:
        node = source["documents"][ref["document"]]["nodes"][ref["node"]]
        if node["name"].endswith("}" + kind):
            return node
    raise AssertionError(path)


def test_legacy_before_normalization(tmp_path: Path) -> None:
    xml = (EXAMPLES / "catalog-v3/metadata.edmx").read_text(encoding="utf8")
    xml = xml.replace(
        "<edmx:Edmx ",
        f'<edmx:Edmx xmlns:x="{CUSTOM}" xmlns:g="{GEN}" xmlns:m="{LEGACY}2007/08/dataservices/metadata" ',
    )
    xml = xml.replace(
        "<edmx:DataServices>",
        '<edmx:DataServices m:DataServiceVersion="3.0" m:MaxDataServiceVersion="3.0">',
    )
    xml = xml.replace(
        "</EntityContainer>",
        '<AssociationSet Name="Orders" Association="E.ItemPurchases"><End Role="Item" EntitySet="Items"/><End Role="Purchase" EntitySet="Purchases"/></AssociationSet></EntityContainer>',
    )
    for kind in (
        "Schema",
        "EntityType",
        "NavigationProperty",
        "Association",
        "AssociationSet",
        "EntitySet",
    ):
        xml = xml.replace(f"<{kind} ", f'<{kind} x:Marker="  001  " ')
    xml = xml.replace(
        "<EntityType ", '<EntityType x:ClrType="Demo.Item, Demo, Version=1.0.0.0" ', 1
    )
    xml = xml.replace(
        "<EntityContainer ",
        '<EntityContainer x:UseClrTypes="true" m:IsDefaultEntityContainer="true" ',
    )
    xml = xml.replace('Nullable="false"', 'Nullable="0" g:StoreGeneratedPattern="Identity"', 1)
    file = tmp_path / "sample.edmx"
    file.write_bytes(xml.encode())
    out = tmp_path / "recipe"
    report = compile_recipe(file, out)
    source = report["source"]
    doc = source["documents"][0]
    assert doc["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert doc["edmx_version"] == "1.0"
    assert doc["protocol"] == {"DataServiceVersion": "3.0", "MaxDataServiceVersion": "3.0"}
    assert doc["schemas"][0]["alias"] == "E"
    assert doc["entity_containers"][0]["attributes"][f"{{{CUSTOM}}}UseClrTypes"] == "true"
    assert node_for(source, "Example.Item", "EntityType")["attributes"][
        f"{{{CUSTOM}}}ClrType"
    ].startswith("Demo.Item")
    prop = node_for(source, "Example.Item/Id", "Property")
    assert prop["attributes"]["Nullable"] == "0"
    assert prop["attributes"][f"{{{GEN}}}StoreGeneratedPattern"] == "Identity"
    assert (
        node_for(source, "Example.Item/Purchases", "NavigationProperty")["attributes"][
            "Relationship"
        ]
        == "E.ItemPurchases"
    )
    marked = {
        node["name"].split("}")[-1]
        for node in doc["nodes"]
        if node["attributes"].get(f"{{{CUSTOM}}}Marker") == "  001  "
    }
    assert marked == {
        "Schema",
        "EntityType",
        "NavigationProperty",
        "Association",
        "AssociationSet",
        "EntitySet",
    }
    for name in ("schema.html", "schema.md"):
        rendered = (out / name).read_text(encoding="utf8")
        for term in (
            "Source",
            "ClrType",
            "MaxDataServiceVersion",
            "UseClrTypes",
            "IsDefaultEntityContainer",
            "StoreGeneratedPattern",
        ):
            assert term in rendered


def modern(body: str, refs: str = "") -> str:
    return f"""<x:Edmx xmlns:x="{MODERN}edmx" xmlns="{MODERN}edm" Version="4.01"
    xmlns:tag="urn:outer">{refs}<x:DataServices>{body}</x:DataServices></x:Edmx>"""


def test_external_targets_nested_expressions_scopes_and_mixed_content(tmp_path: Path) -> None:
    xml = modern(
        """<Schema Namespace="Example" Alias="E">
    <ComplexType Name="Label" tag:Flag="01"><Property Name="Text" Type="Edm.String"/></ComplexType>
    <EntityType Name="Book"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    <Property Name="Title" Type="Edm.String" xmlns:tag="urn:inner" FutureFacet=" 007 ">
    <tag:Note tag:Scale="002">before<tag:Child/>after</tag:Note>
    <tag:Note>&lt;script&gt;bad()&lt;/script&gt;</tag:Note>
    <Annotation Term="Extra.Hint" Qualifier="A"><Record><PropertyValue Property="Label">
    <String>A &amp; B</String></PropertyValue></Record></Annotation>
    <Annotation Term="Extra.Hint" Qualifier="B" String="Repeated"/>
    </Property><Property Name="Label" Type="E.Label" tag:Flag="02"/>
    </EntityType></Schema>""",
        """<x:Reference Uri="notes.xml"><x:IncludeAnnotations TermNamespace="Extra"/></x:Reference>""",
    )
    note = modern(
        """<Schema Namespace="Notes"><Annotations Target="A.Book/Title" Qualifier="Group">
    <Annotation Term="Extra.Help" String="External help"/></Annotations></Schema>""",
        """<x:Reference Uri="entry.xml"><x:Include Namespace="Example" Alias="A"/></x:Reference>""",
    )
    file = tmp_path / "entry.xml"
    file.write_bytes(xml.encode())
    other = tmp_path / "notes.xml"
    other.write_bytes(note.encode())
    out = tmp_path / "recipe"
    options = [("notes.xml", str(other))]
    compile_recipe(file, out, references_from_files=options)
    saved = {p.name: p.read_bytes() for p in out.iterdir()}
    compile_recipe(file, out, references_from_files=options)
    assert saved == {p.name: p.read_bytes() for p in out.iterdir()}
    source = json.loads(saved["mapping.json"])["source"]
    doc, extra = source["documents"]
    assert doc["protocol"] == {"ODataVersion": "4.01"}
    assert extra["sha256"] == hashlib.sha256(other.read_bytes()).hexdigest()
    title = node_for(source, "Example.Book/Title", "Property")
    assert title["attributes"]["FutureFacet"] == " 007 "
    scopes = [d for d in doc["namespace_declarations"] if d["prefix"] == "tag"]
    assert [d["uri"] for d in scopes] == ["urn:outer", "urn:inner"]
    nodes = doc["nodes"]
    assert nodes[scopes[1]["scope"]] == title
    assert node_for(source, "Example.Label", "ComplexType")["attributes"]["{urn:outer}Flag"] == "01"
    assert (
        node_for(source, "Example.Book/Label", "Property")["attributes"]["{urn:outer}Flag"] == "02"
    )
    first, second, a, b = [nodes[i] for i in title["annotations"]["elements"]]
    assert first["name"] == second["name"] == "{urn:inner}Note"
    assert first["attributes"]["{urn:inner}Scale"] == "002"
    assert first["text"] == "before" and nodes[first["children"][0]]["tail"] == "after"
    assert doc["annotation_counts"]["{urn:inner}Note"] == 2
    assert [a["attributes"]["Qualifier"], b["attributes"]["Qualifier"]] == ["A", "B"]
    nested = a
    for tag in ("Record", "PropertyValue", "String"):
        nested = nodes[nested["children"][0]]
        assert nested["name"] == f"{{{MODERN}edm}}{tag}"
    assert nested["text"] == "A & B"
    group = node_for(source, "Example.Book/Title", "Annotations")
    assert group["attributes"] == {"Target": "A.Book/Title", "Qualifier": "Group"}
    html = saved["schema.html"].decode()
    assert "<script>bad()" not in html and "&lt;script&gt;bad()" in html
    assert html.count("External help") >= 2
    assert "Example.Book/Title" in saved["schema.md"].decode()


def test_storage_descriptions_match_compiled_fields() -> None:
    types = {
        "Int64": "integer",
        "Decimal": "decimal-string",
        "Date": "iso8601",
        "DateTimeOffset": "iso8601",
        "TimeOfDay": "iso8601",
        "Duration": "day-time-duration",
        "String": "text",
        "Binary": "bytes",
        "Boolean": "boolean",
        "Guid": "uuid",
        "Double": "ieee754",
        "Single": "ieee754",
        "GeometryPolygon": "ewkt",
    }
    properties = "".join(f'<Property Name="P{name}" Type="Edm.{name}"/>' for name in types)
    xml = modern(f"""<Schema Namespace="Example">
    <TypeDefinition Name="Price" UnderlyingType="Edm.Decimal" Precision="8" Scale="2"/>
    <EntityType Name="Entry"><Key><PropertyRef Name="Stamp"/></Key>
    <Property Name="Stamp" Type="Edm.DateTimeOffset" Nullable="false"/>
    <Property Name="Position" Type="Edm.GeographyPoint"/>
    <Property Name="Price" Type="Example.Price"/>
    <Property Name="Labels" Type="Collection(Edm.String)"/>
    <Property Name="Code" Type="Edm.String" MaxLength="4" Unicode="false">
    <Annotation Term="Semantics.FixedLength" Bool="true"/></Property>
    {properties}</EntityType></Schema>""")
    model = Model(xml)
    _, report = compile_model(model, model.relationships())
    fields = report["entities"]["Example.Entry"]["properties"]
    for name, representation in types.items():
        field = fields["P" + name]
        storage = field["storage"]
        assert storage["primitive"] == "Edm." + name
        assert storage["format"] == representation
        assert storage["declared_type"] == field["sqlite_type"]
        assert storage["encode"] == f"odatasql.edm.{name}.to_sql"
        assert storage["decode"] == f"odatasql.edm.{name}.from_sql"
        assert "notes" in field
    assert fields["Stamp"]["storage"]["offset"] == "utc"
    assert fields["Stamp"]["storage"]["encode"] == fields["Stamp"]["key_codec"]
    assert fields["PDateTimeOffset"]["storage"]["offset"] == "preserve"
    assert fields["PDateTimeOffset"]["storage"]["separator"] == "T"
    assert fields["PInt64"]["storage"]["maximum"] == "9223372036854775807"
    assert fields["PDecimal"]["storage"]["special_values"] == []
    assert fields["PBinary"]["storage"]["transport"] == "base64url"
    assert fields["PBoolean"]["storage"]["true"] == 1
    assert fields["PDouble"]["storage"]["bits"] == 64
    assert fields["PSingle"]["storage"]["bits"] == 32
    assert fields["Code"]["storage"]["fixed_length"]
    assert not fields["Code"]["storage"]["unicode"]
    assert fields["Price"]["storage"]["effective_facets"] == {"Precision": "8", "Scale": "2"}
    assert report["collections"][0]["item_properties"]["value"]["storage"]["format"] == "text"
    assert report["structured_properties"][0]["storage"]["format"] == "coordinate-columns"


def test_legacy_storage_contracts() -> None:
    model = Model(f"""<Edmx xmlns="{LEGACY}2007/06/edmx"><DataServices>
    <Schema xmlns="{LEGACY}2009/11/edm" Namespace="Example">
    <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Decimal" Nullable="false" Precision="9" Scale="4"/>
    <Property Name="Clock" Type="Edm.Time"/>
    <Property Name="Stamp" Type="Edm.DateTime"/>
    <Property Name="Data" Type="Edm.Binary" FixedLength="1" MaxLength="12"/>
    </EntityType></Schema></DataServices></Edmx>""")
    _, report = compile_model(model, model.relationships())
    fields = report["entities"]["Example.Entry"]["properties"]
    assert not fields["Id"]["storage"]["scale_preserved"]
    assert fields["Clock"]["storage"]["format"] == "day-time-duration"
    assert fields["Stamp"]["storage"]["offset"] == "none"
    assert fields["Data"]["storage"]["transport"] == "base64"
    assert fields["Data"]["storage"]["fixed_length"]


@pytest.mark.parametrize(
    "extension",
    [
        'tag:Password="sensitive-fixture-abcdef"',
        'tag:Info="https://example.invalid/data?access_token=sensitive-fixture-abcdef"',
        'tag:Info="Bearer sensitive-fixture-abcdef"',
    ],
)
def test_embedded_credential_is_not_published(tmp_path: Path, extension: str) -> None:
    xml = modern(f"""<Schema Namespace="Example"><EntityType Name="Entry" {extension}>
    <Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType></Schema>""")
    file = tmp_path / "entry.edmx"
    file.write_bytes(xml.encode())
    with pytest.raises(ValueError, match="embedded credentials") as error:
        compile_recipe(file, tmp_path / "recipe")
    assert "sensitive-fixture" not in str(error.value)
    assert not (tmp_path / "recipe").exists()
