"""Build an offline recipe from documents with different namespace scopes."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.capture.generic import inventory
from odatasql.csdl import SchemaNamespace
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

ROOT = Path(__file__).resolve().parents[2]
ENTRY_URI = "https://example.test/catalog/$metadata"
DOMAIN_URI = "https://example.test/catalog/models/domain.xml"
VALUES_URI = "https://example.test/shared/values.xml"


def edmx(schemas: str, references: str = "") -> bytes:
    return f"""<edmx:Edmx xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx"
        xmlns="http://docs.oasis-open.org/odata/ns/edm" Version="4.01">
        {references}<edmx:DataServices>{schemas}</edmx:DataServices></edmx:Edmx>""".encode()


ENTRY = edmx(
    """
    <Schema Namespace="Service">
      <EntityType Name="Order"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="OwnerId" Type="Edm.Int32"/>
        <Property Name="Addresses" Type="Collection(X.Address)" Nullable="false"/>
        <NavigationProperty Name="Owner" Type="X.Person">
          <ReferentialConstraint Property="OwnerId" ReferencedProperty="Id"/>
        </NavigationProperty>
      </EntityType>
      <EntityContainer Name="Catalog"><EntitySet Name="Orders" EntityType="Service.Order"/></EntityContainer>
    </Schema>""",
    """
    <edmx:Reference Uri="models/domain.xml"><edmx:Include Namespace="Domain" Alias="X"/></edmx:Reference>""",
)

DOMAIN = edmx(
    """
    <Schema Namespace="Domain">
      <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Latest" Type="Parent.Order"/>
      </EntityType>
      <ComplexType Name="Address"><Property Name="Code" Type="X.Code" Nullable="false"/></ComplexType>
    </Schema>
    <Schema Namespace="Other"><EntityType Name="Hidden"/></Schema>""",
    """
    <edmx:Reference xml:base="../../" Uri="shared/values.xml">
      <edmx:Include Namespace="ValueTypes" Alias="X"/>
    </edmx:Reference>
    <edmx:Reference Uri="../$metadata"><edmx:Include Namespace="Service" Alias="Parent"/></edmx:Reference>""",
)

VALUES = edmx("""
    <Schema Namespace="ValueTypes">
      <TypeDefinition Name="Code" UnderlyingType="Edm.String" MaxLength="2"/>
      <EntityType Name="Unrelated"/>
    </Schema>""")


def test_linked_operation_signatures_keep_the_declaring_documents_aliases() -> None:
    operation = """<Function Name="Find">
        <Parameter Name="codes" Type="Collection(X.Code)">
          <Annotation Term="Org.OData.Validation.V1.AllowedValues"><Collection/></Annotation>
        </Parameter><ReturnType Type="Edm.String"/>
      </Function>"""
    entry = edmx(
        f'<Schema Namespace="Service"><EntityType Name="Item"/>{operation}</Schema>',
        '<edmx:Reference Uri="models/domain.xml"><edmx:Include Namespace="Domain" Alias="X"/></edmx:Reference>',
    )
    domain = edmx(
        f'<Schema Namespace="Domain"><TypeDefinition Name="Code" UnderlyingType="Edm.String"/>{operation}</Schema>',
        '<edmx:Reference Uri="../../shared/values.xml"><edmx:Include Namespace="ValueTypes" Alias="X"/></edmx:Reference>',
    )
    model = Model(entry, metadata_uri=ENTRY_URI, references={DOMAIN_URI: domain})
    _, report = compile_model(model, model.relationships())
    assert {rule["target"] for rule in report["application_allowed_values"]} == {
        "Service.Find(Collection(Domain.Code))/codes",
        "Domain.Find(Collection(ValueTypes.Code))/codes",
    }


def test_offline_cli_links_cycles_collections_and_foreign_keys(tmp_path: Path) -> None:
    for name, data in (("entry", ENTRY), ("domain", DOMAIN), ("values", VALUES)):
        (tmp_path / name).write_bytes(data)
    out = tmp_path / "recipe"
    command = [
        sys.executable,
        "-m",
        "odatasql.sqlite",
        str(tmp_path / "entry"),
        "--out",
        str(out),
        "--metadata-uri",
        ENTRY_URI,
        "--reference",
        "models/domain.xml",
        str(tmp_path / "domain"),
        "--reference",
        VALUES_URI,
        str(tmp_path / "values"),
    ]
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "mapping.json").read_bytes())
    assert set(report["entities"]) == {"Service.Order", "Domain.Person"}
    assert report["input_sha256"] == {
        "metadata": hashlib.sha256(ENTRY).hexdigest(),
        "references": {
            DOMAIN_URI: hashlib.sha256(DOMAIN).hexdigest(),
            VALUES_URI: hashlib.sha256(VALUES).hexdigest(),
        },
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        db.execute("INSERT INTO Person(Id) VALUES (1)")
        db.execute('INSERT INTO "Order"(Id,OwnerId) VALUES (2,1)')
        db.execute("INSERT INTO Order__Addresses(owner__Id,ordinal,value__Code) VALUES (2,0,'AB')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE "Order" SET OwnerId=3')
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Order__Addresses SET value__Code='long'")


def test_imports_directly_included_subtypes_and_base_containers() -> None:
    service = edmx(
        """
        <Schema Namespace="Service">
          <EntityContainer Name="Catalog" Extends="X.BaseCatalog"/>
        </Schema>""",
        """<edmx:Reference Uri="types"><edmx:Include Namespace="Domain" Alias="X"/></edmx:Reference>""",
    )
    domain = edmx("""
        <Schema Namespace="Domain" Alias="Local">
          <EntityType Name="Base"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          </EntityType>
          <EntityType Name="Special" BaseType="Local.Base"><Property Name="Detail" Type="Edm.String"/></EntityType>
          <EntityContainer Name="BaseCatalog"><EntitySet Name="Records" EntityType="Local.Base"/></EntityContainer>
        </Schema>""")
    with pytest.raises(ValueError, match="Supply --reference.*types"):
        Model(service)
    model = Model(service, references={"types": domain})
    sql, mapping = compile_model(model, model.relationships())
    records = mapping["entity_containers"]["Service.Catalog"]["resources"]["Records"]
    assert records["entity_type"] == "Domain.Base"
    assert mapping["entities"]["Domain.Special"]["write_tables"] == ["Base", "Special"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Special(Id, Detail) VALUES (1, 'detail')")
        db.execute("INSERT INTO Base(Id) VALUES (1)")
        db.execute("INSERT INTO Special(Id, Detail) VALUES (1, 'detail')")


def test_missing_direct_reference_names_the_input_to_supply() -> None:
    with pytest.raises(ValueError, match="Supply --reference.*models/domain.xml"):
        model = Model(ENTRY)
        model.relationships()


@pytest.mark.parametrize(
    ("entry", "domain", "references", "error"),
    [
        (ENTRY, DOMAIN, {}, "Supply --reference.*values.xml"),
        (
            ENTRY,
            DOMAIN.replace(b'Namespace="Domain"', b'Namespace="Renamed"'),
            {VALUES_URI: VALUES},
            "does not declare included namespace Domain",
        ),
        (
            ENTRY.replace(b"X.Address", b"ValueTypes.Code"),
            DOMAIN,
            {VALUES_URI: VALUES},
            "outside.*scope",
        ),
        (
            ENTRY.replace(b"X.Address", b"Other.Hidden"),
            DOMAIN,
            {VALUES_URI: VALUES},
            "outside.*scope",
        ),
        (
            ENTRY.replace(b'Alias="X"', b'Alias="Service"'),
            DOMAIN,
            {VALUES_URI: VALUES},
            "conflicting.*alias",
        ),
        (ENTRY, DOMAIN, {VALUES_URI: VALUES, "unused.xml": VALUES}, "Unused reference document"),
        (
            ENTRY,
            DOMAIN,
            {VALUES_URI: VALUES.replace(b'Name="Code"', b'Name="OtherCode"')},
            "does not declare ValueTypes.Code",
        ),
    ],
)
def test_resolution_errors_identify_the_document_or_type(
    entry: bytes, domain: bytes, references: dict[str, bytes], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        Model(entry, metadata_uri=ENTRY_URI, references={DOMAIN_URI: domain, **references})


def include(uri: str, namespace: str, alias: str) -> str:
    return f'<edmx:Reference Uri="{uri}"><edmx:Include Namespace="{namespace}" Alias="{alias}"/></edmx:Reference>'


def entity(name: str, members: str = "") -> str:
    return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>"""


def side_document(
    namespace: str, target: str, common_source: str = "shared.xml", *, with_code: bool = True
) -> bytes:
    code = '<Property Name="Code" Type="V.Code"/>' if with_code else ""
    return edmx(
        f'<Schema Namespace="{namespace}">'
        + entity(
            "Item",
            f"""
      <Property Name="OwnerId" Type="Edm.Int32"/>
      <NavigationProperty Name="Owner" Type="V.{target}">
        <ReferentialConstraint Property="OwnerId" ReferencedProperty="Id"/>
      </NavigationProperty>{code}""",
        )
        + "</Schema>",
        include(common_source, "Shared", "V")
        + include(f"unused-{namespace}", "Aux" + namespace, "Aux"),
    )


def service_document(left_first: bool) -> bytes:
    links = [include("left.xml", "Left", "L"), include("right.xml", "Right", "R")]
    return edmx(
        """<Schema Namespace="Service"><EntityContainer Name="Api">
      <EntitySet Name="LeftItems" EntityType="L.Item"/><EntitySet Name="RightItems" EntityType="R.Item"/>
      </EntityContainer></Schema>""",
        "".join(links if left_first else reversed(links)),
    )


CODE = '<TypeDefinition Name="Code" UnderlyingType="Edm.String" MaxLength="2"/>'


def test_diamond_references_produce_identical_recipes_and_keep_transitive_declarations_scoped(
    tmp_path: Path,
) -> None:
    references = {
        "left.xml": side_document("Left", "Account"),
        "right.xml": side_document("Right", "Contact", "./shared.xml"),
        "shared.xml": edmx(
            '<Schema Namespace="Shared">'
            + entity("Contact")
            + CODE
            + entity("Account")
            + '<EntityType Name="Unused"/></Schema>'
        ),
    }
    for uri, raw in references.items():
        (tmp_path / uri).write_bytes(raw)
    outputs = []
    for left_first in (True, False):
        entry = tmp_path / "entry.edmx"
        entry.write_bytes(service_document(left_first))
        out = tmp_path / "recipe"
        command = [sys.executable, "-m", "odatasql.sqlite", str(entry), "--out", str(out)]
        for uri in (list(references) if left_first else reversed(references)):
            command.extend(["--reference", uri, str(tmp_path / uri)])
        subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
        report = json.loads((out / "mapping.json").read_bytes())
        assert (
            report["input_sha256"].pop("metadata") == hashlib.sha256(entry.read_bytes()).hexdigest()
        )
        # Entry references retain their original order. Linked documents stay identical.
        entry_facts = report["source"]["documents"].pop(0)
        assert entry_facts["sha256"] == hashlib.sha256(entry.read_bytes()).hexdigest()
        outputs.append(((out / "schema.sql").read_bytes(), report))
    assert outputs[0] == outputs[1]
    sql, report = outputs[0]
    assert list(report["entities"]) == [
        "Left.Item",
        "Right.Item",
        "Shared.Contact",
        "Shared.Account",
    ]
    assert [item["uri"] for item in report["unresolved_includes"]] == [
        "unused-Left",
        "unused-Right",
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql.decode())
        db.execute("INSERT INTO Account VALUES (1)")
        db.execute("INSERT INTO Contact VALUES (2)")
        for table, owner in (("Left.Item", 1), ("Right.Item", 2)):
            statement = f'INSERT INTO "{table}"(Id,OwnerId,Code) VALUES (1,?,?)'
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                db.execute(statement, (3 - owner, "ok"))
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(statement, (owner, "long"))
            db.execute(statement, (owner, "ok"))


@pytest.mark.parametrize("left_first", [False, True])
def test_disjoint_transitive_declarations_cannot_merge_two_sources_for_one_namespace(
    left_first: bool,
) -> None:
    # Distinct type names would otherwise hide the conflicting namespace revisions.
    left = side_document("Left", "Account", "v1.xml", with_code=False)
    right = side_document("Right", "Contact", "v2.xml", with_code=False)
    references = {
        "left.xml": left,
        "right.xml": right,
        "v1.xml": edmx('<Schema Namespace="Shared">' + entity("Account") + "</Schema>"),
        "v2.xml": edmx('<Schema Namespace="Shared">' + entity("Contact") + "</Schema>"),
    }
    with pytest.raises(
        ValueError, match=r"Schema namespace Shared resolves to both v1\.xml and v2\.xml"
    ):
        Model(service_document(left_first), references=references)


@pytest.mark.parametrize(
    ("first", "second", "error"),
    [
        ('Namespace="A" Alias="X"', 'Namespace="B" Alias="X"', "conflicting or reserved alias X"),
        ('Namespace="A" Alias="B"', 'Namespace="B"', "conflicting or reserved alias B"),
        ('Namespace="A" Alias="Edm"', 'Namespace="B"', "conflicting or reserved alias Edm"),
        ('Namespace="A"', 'Namespace="A"', "duplicate schema namespace A"),
        ('Namespace="A" Alias=""', 'Namespace="B"', "simple identifier"),
        ('Namespace="A" Alias="x.y"', 'Namespace="B"', "simple identifier"),
        ('Namespace="A"', 'Namespace="Transient"', "reserved schema namespace"),
    ],
)
@pytest.mark.parametrize("external", [False, True])
def test_local_and_referenced_models_enforce_the_same_namespace_rules(
    first: str, second: str, error: str, external: bool
) -> None:
    schema = edmx(
        f"<Schema {first}>"
        + entity("One")
        + f"</Schema><Schema {second}>"
        + entity("Two")
        + "</Schema>"
    )
    root = edmx('<Schema Namespace="Service"/>', include("types.xml", "A", "Imported"))
    entry, references = (root, {"types.xml": schema}) if external else (schema, {})
    with pytest.raises(ValueError, match=error):
        Model(entry, references=references)


def test_namespace_declared_outside_the_included_schema_does_not_claim_its_name() -> None:
    hidden = '<Schema Namespace="Shared">' + entity("Shadow") + "</Schema>"
    left = side_document("Left", "Account")
    right = edmx('<Schema Namespace="Right">' + entity("Item") + "</Schema>" + hidden)
    sources = {
        "left.xml": left,
        "right.xml": right,
        "shared.xml": edmx('<Schema Namespace="Shared">' + entity("Account") + CODE + "</Schema>"),
    }
    model = Model(service_document(False), references=sources)
    _, report = compile_model(model, model.relationships())
    assert set(report["entities"]) == {"Left.Item", "Right.Item", "Shared.Account"}


def test_namespace_length_is_counted_in_unicode_code_points() -> None:
    part = "𐐀" * 127
    longest = ".".join([part] * 4)
    assert len(longest) == 511 and SchemaNamespace(longest) == longest
    with pytest.raises(ValueError, match="schema namespace"):
        SchemaNamespace(longest + "a")


@pytest.mark.parametrize("namespace", ["A..B", ".A", "A.", "1bad", "a" * 129, "Edm"])
def test_invalid_included_namespace_fails_without_needing_the_external_file(namespace: str) -> None:
    raw = edmx(
        '<Schema Namespace="Service">' + entity("Item") + "</Schema>",
        include("unavailable.xml", namespace, "Other"),
    )
    with pytest.raises(ValueError, match="simple identifier|reserved schema namespace"):
        Model(raw)


@pytest.mark.parametrize("version", ["4.0", "4.01"])
@pytest.mark.parametrize(
    "child",
    [
        "",
        '<Annotation Term="Core.Description" String="Only documentation"/>',
        '<other:Include xmlns:other="urn:example:other" Namespace="Outside"/>',
    ],
)
def test_reference_requires_an_edmx_selector(version: str, child: str) -> None:
    """Capture and compilation diagnose empty reference selections without reading the URI."""
    raw = edmx(
        '<Schema Namespace="Orders">' + entity("Order") + "</Schema>",
        f'<edmx:Reference Uri="other.xml">{child}</edmx:Reference>',
    ).replace(b'Version="4.01"', f'Version="{version}"'.encode())
    for reader in (inventory, Model):
        with pytest.raises(ValueError, match=r"other\.xml.*Include or IncludeAnnotations"):
            reader(raw, metadata_uri=ENTRY_URI)


@pytest.mark.parametrize("through_dependency", [False, True])
def test_missing_type_in_whole_schema_has_a_source_diagnostic(through_dependency: bool) -> None:
    """Loading a whole namespace must still validate each type referenced within it."""
    order = entity("Order").replace(
        "</EntityType>", '<Property Name="Line" Type="D.Missing"/></EntityType>'
    )
    domain = include("types.xml", "Domain", "D")
    shop = edmx('<Schema Namespace="Shop">' + order + "</Schema>", domain)
    source = shop
    references = {
        "types.xml": edmx('<Schema Namespace="Domain">' + entity("Existing") + "</Schema>")
    }
    if through_dependency:
        references["shop.xml"] = shop
        source = edmx('<Schema Namespace="Start"/>', domain + include("shop.xml", "Shop", "S"))
    with pytest.raises(ValueError, match=r"types[.]xml does not declare Domain[.]Missing"):
        Model(source, references=references)


def test_reference_requires_its_uri_for_both_readers() -> None:
    """A missing URI is an actionable metadata error in either entry point."""
    raw = edmx(
        '<Schema Namespace="Orders">' + entity("Order") + "</Schema>",
        '<edmx:Reference><edmx:Include Namespace="Other"/></edmx:Reference>',
    )
    for reader in (inventory, Model):
        with pytest.raises(ValueError, match="EDMX Reference requires a Uri"):
            reader(raw, metadata_uri=ENTRY_URI)
