"""Exercise inherited service collections from EDMX metadata through capture and SQLite."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.capture.generic import inventory, main
from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

LEGACY = """<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0">
<DataServices><Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Shop" Alias="S"
 xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">
<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
<NavigationProperty Name="Peers" Relationship="S.Related" FromRole="Source" ToRole="Peer"/></EntityType>
<Association Name="Related"><End Role="Source" Type="S.Item" Multiplicity="*"/>
<End Role="Peer" Type="S.Item" Multiplicity="*"/></Association>
<EntityContainer Name="Api" Extends="Middle" m:IsDefaultEntityContainer="true"/>
<EntityContainer Name="Base"><EntitySet Name="Items" EntityType="S.Item"/></EntityContainer>
<EntityContainer Name="Middle" Extends="Base"/>
</Schema></DataServices></Edmx>"""


def test_legacy_full_capture_probes_inherited_root_once_and_recipe_preserves_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    urls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.url is not None
        urls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response._content = (
            LEGACY.encode() if request.url.endswith("$metadata") else b'{"value":[]}'
        )
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    out = tmp_path / "capture"
    main(["--service-url", "https://example.test/catalog", "--out", str(out), "--mode", "full"])
    assert urls == [
        "https://example.test/catalog/$metadata",
        "https://example.test/catalog/",
        "https://example.test/catalog/Items?$top=0",
        "https://example.test/catalog/Items?$top=0&$expand=Peers",
    ]
    sets = json.loads((out / "schema.json").read_text())["entity_sets"]
    assert {s["container"]: s["root_collection"] for s in sets} == {
        "Api": True,
        "Middle": False,
        "Base": False,
    }
    assert all(s["declaration"] == "Shop.Base/Items" for s in sets)
    summary = json.loads((out / "summary.json").read_text())
    assert summary["declared_sets"] == 1
    probes = summary["probes"]
    assert [(p["container_name"], p["declaration"]) for p in probes if p.get("status") == 200] == [
        ("Shop.Api", "Shop.Base/Items")
    ]
    model = Model((out / "raw/metadata.xml").read_bytes())
    sql, mapping = compile_model(model, model.relationships())
    effective = mapping["entity_containers"]["Shop.Api"]
    assert effective["extends"] == "Shop.Middle"
    assert effective["resources"]["Items"]["origin"] == "Shop.Base/Items"
    assert not mapping["shared_entity_set_keys"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (7)")
        assert db.execute("SELECT Id FROM Item").fetchall() == [(7,)]


def test_extension_cycle_exposes_each_set_once_per_container() -> None:
    xml = LEGACY.replace('Name="Base"><EntitySet', 'Name="Base" Extends="Api"><EntitySet')
    sets = inventory(xml)["entity_sets"]
    assert sorted((s["container"], s["name"]) for s in sets) == [
        ("Api", "Items"),
        ("Base", "Items"),
        ("Middle", "Items"),
    ]


def modern(schemas: str, references: str = "") -> str:
    return f'<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">{references}<DataServices>{schemas}</DataServices></Edmx>'


EDM = "http://docs.oasis-open.org/odata/ns/edm"


def test_overridden_set_uses_derived_type_and_navigation_and_namespaces_remain_distinct() -> None:
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="Shop" Alias="S">
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Related" Type="Collection(S.Item)"/></EntityType>
        <EntityType Name="Book" BaseType="S.Item"><NavigationProperty Name="Previous" Type="S.Book"/></EntityType>
        <EntityContainer Name="Base"><EntitySet Name="Items" EntityType="S.Item"/></EntityContainer></Schema>
        <Schema xmlns="{EDM}" Namespace="Retail"><EntityContainer Name="Api" Extends="S.Base">
        <EntitySet Name="Items" EntityType="S.Book"/></EntityContainer></Schema>
        <Schema xmlns="{EDM}" Namespace="Wholesale"><EntityContainer Name="Api" Extends="Retail.Api"/></Schema>"""
    )
    inventory_rows = inventory(xml)["entity_sets"]
    assert {
        s["container_name"]: (s["declaration"], s["type"], s["navigation"]) for s in inventory_rows
    } == {
        "Shop.Base": ("Shop.Base/Items", "S.Item", ["Related"]),
        "Retail.Api": ("Retail.Api/Items", "S.Book", ["Previous", "Related"]),
        "Wholesale.Api": ("Retail.Api/Items", "S.Book", ["Previous", "Related"]),
    }
    assert all(not s["root_collection"] for s in inventory_rows)
    model = Model(xml)
    _, mapping = compile_model(model, model.relationships())
    inherited = mapping["entity_containers"]["Wholesale.Api"]["resources"]["Items"]
    assert (inherited["declaration"], inherited["origin"]) == (
        "Retail.Api/Items",
        "Shop.Base/Items",
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_singleton_inventory_matches_the_compiled_resources_across_extensions(
    reverse: bool,
) -> None:
    base = f"""<Schema xmlns="{EDM}" Namespace="Core" Alias="C">
        <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Peer" Type="C.Person"/></EntityType>
        <EntityContainer Name="Directory"><EntitySet Name="People" EntityType="C.Person"/>
          <Singleton Name="Lead" Type="C.Person"><NavigationPropertyBinding Path="Peer" Target="People"/></Singleton>
        </EntityContainer></Schema>"""
    extension = f"""<Schema xmlns="{EDM}" Namespace="Office" Alias="O">
        <EntityType Name="Manager" BaseType="C.Person"><NavigationProperty Name="Deputy" Type="C.Person"/></EntityType>
        <EntityContainer Name="Admin" Extends="C.Directory"><Singleton Name="Lead" Type="O.Manager" Nullable="true">
          <NavigationPropertyBinding Path="Deputy" Target="People"/></Singleton></EntityContainer></Schema>"""
    inherited = f'<Schema xmlns="{EDM}" Namespace="Branch"><EntityContainer Name="Api" Extends="O.Admin"/></Schema>'
    xml = modern("".join((inherited, extension, base) if reverse else (base, extension, inherited)))
    capture = inventory(xml)
    _, mapping = compile_schema(xml)
    rows = {s["container_name"]: s for s in capture["singletons"]}
    assert set(rows) == {"Core.Directory", "Office.Admin", "Branch.Api"}
    for container, row in rows.items():
        compiled = mapping["entity_containers"][container]["resources"]["Lead"]
        for key in (
            "entity_type",
            "origin",
            "declaration",
            "nullable",
            "declared_navigation_bindings",
        ):
            assert row[key] == compiled[key]
        assert row["origin"] == "Core.Directory/Lead"
        assert row["navigation"] == (
            ["Peer"] if container == "Core.Directory" else ["Deputy", "Peer"]
        )
        assert "unresolved_entity_type" not in row
    assert rows["Branch.Api"]["declaration"] == "Office.Admin/Lead"
    assert rows["Branch.Api"]["declared_navigation_bindings"] == {"Deputy": "People"}
    assert rows["Core.Directory"]["nullable"] is False and rows["Office.Admin"]["nullable"] is True


def test_singleton_inventory_keeps_the_known_part_of_an_external_type_hierarchy() -> None:
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="Local">
        <EntityType Name="Staff" BaseType="X.Person"><NavigationProperty Name="Partner" Type="X.Person"/></EntityType>
        <EntityContainer Name="Api"><Singleton Name="Current" Type="Local.Staff"/>
          <Singleton Name="Remote" Type="X.Person"/></EntityContainer></Schema>""",
        '<Reference Uri="shared.xml"><Include Namespace="Shared" Alias="X"/></Reference>',
    )
    current, remote = inventory(xml)["singletons"]
    assert current["navigation"] == ["Partner"] and remote["navigation"] == []
    assert current["unresolved_entity_type"] == remote["unresolved_entity_type"] == "Shared.Person"
    assert remote["type"] == "X.Person" and remote["entity_type"] == "Shared.Person"


@pytest.mark.parametrize(
    ("version", "nullable", "error"),
    [("4.0", "false", "requires OData 4.01"), ("4.01", "yes", "invalid singleton Nullable")],
)
def test_capture_and_compiler_agree_on_invalid_singleton_nullability(
    version: str, nullable: str, error: str
) -> None:
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="D"><EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityContainer Name="Api"><Singleton Name="Current" Type="D.Item" Nullable="{nullable}"/>
        </EntityContainer></Schema>"""
    ).replace('Version="4.01"', f'Version="{version}"')
    for read in (inventory, compile_schema):
        with pytest.raises(ValueError, match=error):
            read(xml)


@pytest.mark.parametrize("kind", ["EntitySet", "Singleton"])
def test_capture_rejects_incompatible_known_override(kind: str) -> None:
    attribute = "Type" if kind == "Singleton" else "EntityType"
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="D"><EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityContainer Name="Base"><{kind} Name="Top" {attribute}="D.Item"/></EntityContainer>
        <EntityContainer Name="Api" Extends="D.Base"><{kind} Name="Top" {attribute}="D.Item"/></EntityContainer></Schema>"""
    )
    for read in (inventory, compile_schema):
        with pytest.raises(ValueError, match="D.Api/Top: incompatible resource override"):
            read(xml)


def test_foreign_extension_with_a_navigation_name_does_not_create_a_survey_route() -> None:
    xml = modern(f"""<Schema xmlns="{EDM}" xmlns:ext="urn:extension" Namespace="D">
        <EntityType Name="Item"><ext:NavigationProperty Name="Unused"/>
        <NavigationProperty Name="Peer" Type="D.Item"/></EntityType>
        <EntityContainer Name="Api"><Singleton Name="Current" Type="D.Item"/>
        <EntitySet Name="Items" EntityType="D.Item"/></EntityContainer></Schema>""")
    captured = inventory(xml)
    assert (
        captured["singletons"][0]["navigation"]
        == captured["entity_sets"][0]["navigation"]
        == ["Peer"]
    )


def test_duplicate_singleton_binding_is_ambiguous_for_both_consumers() -> None:
    binding = '<NavigationPropertyBinding Path="Partner" Target="Current"/>'
    xml = modern(f"""<Schema xmlns="{EDM}" Namespace="D"><EntityType Name="Item">
        <NavigationProperty Name="Partner" Type="D.Item"/></EntityType>
        <EntityContainer Name="Api"><Singleton Name="Current" Type="D.Item">{binding}{binding}</Singleton>
        </EntityContainer></Schema>""")
    for read in (inventory, compile_schema):
        with pytest.raises(ValueError, match="D.Api/Current: duplicate navigation binding Partner"):
            read(xml)


def test_external_base_is_identified_even_when_local_sets_can_be_captured() -> None:
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="Local"><EntityContainer Name="Api" Extends="X.Base">
          <EntitySet Name="News" EntityType="Local.Article"/></EntityContainer></Schema>""",
        '<Reference Uri="domain.xml"><Include Namespace="Shared.Domain" Alias="X"/></Reference>',
    )
    report = inventory(xml)
    assert report["unresolved_container_bases"] == [
        {"container": "Local.Api", "base": "Shared.Domain.Base"}
    ]
    (row,) = report["entity_sets"]
    assert row["root_collection"] and row["declaration"] == "Local.Api/News"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            '<EntitySet Name="Query" EntityType="D.Item"/>',
            '<FunctionImport Name="Query" Function="D.Search"/>',
        ),
        (
            '<ActionImport Name="Query" Action="D.Visit"/>',
            '<EntitySet Name="Query" EntityType="D.Item"/>',
        ),
        (
            '<FunctionImport Name="Query" Function="D.Search"/>',
            '<FunctionImport Name="Query" Function="D.Search"/>',
        ),
        (
            '<ActionImport Name="Query" Action="D.Visit"/>',
            '<ActionImport Name="Query" Action="D.Visit"/>',
        ),
    ],
)
@pytest.mark.parametrize("inherit", [True, False])
def test_operation_imports_share_the_resource_namespace_in_capture_and_compilation(
    first: str, second: str, inherit: bool
) -> None:
    containers = (
        f'<EntityContainer Name="Base">{first}</EntityContainer>'
        f'<EntityContainer Name="Api" Extends="D.Base">{second}</EntityContainer>'
        if inherit
        else f'<EntityContainer Name="Api">{first}{second}</EntityContainer>'
    )
    xml = modern(f"""<Schema xmlns="{EDM}" Namespace="D">
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        </EntityType><Function Name="Search"><ReturnType Type="Edm.String"/></Function><Action Name="Visit"/>
        {containers}</Schema>""")
    for read in (inventory, compile_schema):
        with pytest.raises(ValueError, match=r"D.Api/Query"):
            read(xml)


def compile_schema(xml: str | bytes) -> tuple[str, MappingReport]:
    model = Model(xml)
    return compile_model(model, model.relationships())


def test_inheriting_an_operation_import_creates_no_collection_or_extra_table() -> None:
    xml = modern(
        f"""<Schema xmlns="{EDM}" Namespace="D"><EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <Function Name="List"><ReturnType Type="Collection(D.Item)"/></Function>
        <EntityContainer Name="Base"><FunctionImport Name="Search" Function="D.List" IncludeInServiceDocument="true"/>
        </EntityContainer><EntityContainer Name="Api" Extends="D.Base"><EntitySet Name="Items" EntityType="D.Item"/>
        </EntityContainer></Schema>"""
    )
    assert [s["name"] for s in inventory(xml)["entity_sets"]] == ["Items"]
    sql, report = compile_schema(xml)
    assert set(report["entity_containers"]["D.Api"]["resources"]) == {"Items"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall() == [
            ("Item",)
        ]


@pytest.mark.parametrize(
    ("schemas", "includes", "error"),
    [
        (
            ['Namespace="One" Alias="X"', 'Namespace="Two" Alias="X"'],
            [],
            "conflicting or reserved alias X",
        ),
        (['Namespace="One" Alias="X"'], ['Namespace="X"'], "conflicting or reserved alias X"),
        (['Namespace="One"'], ['Namespace="Two" Alias="One"'], "conflicting or reserved alias One"),
        (
            ['Namespace="One" Alias="X"'],
            ['Namespace="Two" Alias="X"'],
            "conflicting or reserved alias X",
        ),
        (
            ['Namespace="One"'],
            ['Namespace="Two" Alias="X"', 'Namespace="Three" Alias="X"'],
            "conflicting or reserved alias X",
        ),
        (['Namespace="One" Alias="Edm"'], [], "conflicting or reserved alias Edm"),
        (['Namespace="One"'], ['Namespace="Two" Alias="X.Y"'], "simple identifier"),
        (['Namespace="One"', 'Namespace="One"'], [], "duplicate schema namespace One"),
        (['Namespace="One"'], ['Namespace="One"'], "duplicate namespace One"),
    ],
)
def test_capture_and_compiler_reject_ambiguous_or_invalid_names(
    schemas: list[str], includes: list[str], error: str
) -> None:
    xml = modern(
        "".join(f'<Schema xmlns="{EDM}" {attrs}/>' for attrs in schemas),
        "".join(
            f'<Reference Uri="{i}.xml"><Include {attrs}/></Reference>'
            for i, attrs in enumerate(includes)
        ),
    )
    for reader in (inventory, Model):
        with pytest.raises(ValueError, match=error):
            reader(xml)


def test_capture_and_compiler_reject_duplicate_resolved_reference_uris() -> None:
    xml = modern(
        f'<Schema xmlns="{EDM}" Namespace="Service"/>',
        '<Reference Uri="nested/types.xml"><Include Namespace="First"/></Reference>'
        '<Reference xml:base="nested/" Uri="types.xml"><Include Namespace="Second"/></Reference>',
    )
    for reader in (inventory, Model):
        with pytest.raises(
            ValueError, match=r"duplicate reference to https://example\.test/nested/types\.xml"
        ):
            reader(xml, metadata_uri="https://example.test/$metadata")


@pytest.mark.parametrize("reverse", [False, True])
def test_alias_matching_a_namespace_prefix_preserves_each_entity_and_its_constraints(
    reverse: bool,
) -> None:
    item = """<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Edm.String"/></EntityType>"""

    def rule(owner: str, value: str) -> str:
        return f"""<Annotations Target="{owner}.Item/Code"><Annotation Term="V.AllowedValues">
            <Collection><Record><PropertyValue Property="Value" String="{value}"/></Record></Collection>
            </Annotation></Annotations>"""

    catalog = f"""<Schema xmlns="{EDM}" Namespace="Catalog" Alias="Short">{item}
        <EntityContainer Name="Api"><EntitySet Name="Local" EntityType="Short.Item"/>
        <EntitySet Name="Other" EntityType="Short.Domain.Item"/></EntityContainer>
        {rule("Short.Domain", "external")}</Schema>"""
    other = (
        f'<Schema xmlns="{EDM}" Namespace="Short.Domain">{item}{rule("Short", "local")}</Schema>'
    )
    ref = '<Reference Uri="validation.xml"><Include Namespace="Org.OData.Validation.V1" Alias="V"/></Reference>'
    xml = modern(other + catalog if reverse else catalog + other, ref)
    assert {s["name"]: s["entity_type"] for s in inventory(xml)["entity_sets"]} == {
        "Local": "Catalog.Item",
        "Other": "Short.Domain.Item",
    }
    sql, mapping = compile_schema(xml)
    tables = {entry["target"]: entry["table"] for entry in mapping["allowed_values"]}
    assert set(tables) == {"Catalog.Item/Code", "Short.Domain.Item/Code"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for owner, good, bad in [
            ("Catalog", "local", "external"),
            ("Short.Domain", "external", "local"),
        ]:
            table = tables[owner + ".Item/Code"]
            insert = f'INSERT INTO "{table}" (Id, Code) VALUES (?, ?)'
            db.execute(insert, (1, good))
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                db.execute(insert, (2, bad))


def test_duplicate_container_is_ambiguous_even_without_sets() -> None:
    xml = modern(
        f'<Schema xmlns="{EDM}" Namespace="Catalog"><EntityContainer Name="Api"/><EntityContainer Name="Api"/></Schema>'
    )
    with pytest.raises(ValueError, match="Duplicate entity container: Catalog.Api"):
        inventory(xml)
