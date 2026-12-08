"""Exercise resource names, runtime entity types, and joined storage through the CLI."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

ROOT = Path(__file__).resolve().parents[2]
METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Books" Alias="B">
    <EntityType Name="Record"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
    <EntityType Name="Edition" BaseType="B.Record"><Property Name="Title" Type="Edm.String"/></EntityType>
    <EntityContainer Name="Common"><EntitySet Name="Library" EntityType="B.Record"/>
      <Singleton Name="Featured" Type="B.Edition"/></EntityContainer>
    <EntityContainer Name="Service" Extends="B.Common">
      <EntitySet Name="Library" EntityType="B.Edition"/>
      <EntitySet Name="Archive" EntityType="B.Record"/>
    </EntityContainer>
  </Schema>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Music">
    <EntityType Name="Record"><Key><PropertyRef Name="No"/></Key>
      <Property Name="No" Type="Edm.Int32" Nullable="false"/></EntityType>
    <EntityContainer Name="Service"><EntitySet Name="Library" EntityType="Music.Record"/></EntityContainer>
  </Schema>
</DataServices></Edmx>"""


def test_cli_reports_destinations_that_can_store_a_fetched_entity(tmp_path: Path) -> None:
    source = tmp_path / "service.edmx"
    source.write_text(METADATA)
    out = tmp_path / "recipe"
    subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(out)],
        check=True,
        cwd=ROOT,
        capture_output=True,
    )
    mapping = json.loads((out / "mapping.json").read_bytes())
    catalog = mapping["entity_containers"]
    service = catalog["Books.Service"]
    assert service["extends"] == "Books.Common"
    library = service["resources"]["Library"]
    assert library["kind"] == "EntitySet"
    assert library["entity_type"] == "Books.Edition"
    assert library["table"] == "Edition"
    assert service["resources"]["Featured"] == catalog["Books.Common"]["resources"]["Featured"]
    assert service["resources"]["Featured"]["kind"] == "Singleton"
    assert catalog["Music.Service"]["resources"]["Library"]["table"] == "Music.Record"
    assert mapping["shared_entity_set_keys"] == {
        "Books.Record": ["Books.Common/Library", "Books.Service/Archive"]
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        base, derived = mapping["entities"][library["entity_type"]]["write_tables"]
        scope = mapping["entities"][library["entity_type"]]["set_column"]
        db.execute(f'INSERT INTO "{base}" ("{scope}",Id) VALUES (?,?)', (library["origin"], 42))
        db.execute(
            f'INSERT INTO "{derived}" ("{scope}",Id,Title) VALUES (?,?,?)',
            (library["origin"], 42, "Stories"),
        )
        assert db.execute(
            f'SELECT Title FROM "{derived}" JOIN "{base}" USING ("{scope}",Id)'
        ).fetchone() == ("Stories",)


def test_catalog_property_targets_match_physical_sqlite_objects() -> None:
    """Resolve inherited keys, nested values, collections and both navigation ends."""
    model = Model((ROOT / "examples/catalog-v4/metadata.edmx").read_bytes())
    sql, report = compile_model(model, model.relationships())
    targets = report["entities"]["Example.Item"]["property_targets"]
    assert targets["Details/Label"] == [{"object": "Item", "column": "Details__Label"}]
    assert targets["Id"] == [{"object": table, "column": "Id"} for table in ("Record", "Item")]
    assert {"object": "Item__Tags", "column": None} in targets["Tags"]
    assert (
        targets["Purchases"] == report["entities"]["Example.Purchase"]["property_targets"]["Item"]
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for entity in report["entities"].values():
            for locations in entity["property_targets"].values():
                for location in locations:
                    columns = db.execute(
                        "SELECT name FROM pragma_table_xinfo(?)", (location["object"],)
                    ).fetchall()
                    assert columns
                    if location["column"] is not None:
                        assert (location["column"],) in columns


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ('Name="Archive"', 'Name="Library"', "Duplicate resource"),
        ('EntityType="B.Edition"/>', 'EntityType="Music.Record"/>', "incompatible"),
        (
            'Name="Featured" Type="B.Edition"',
            'Name="Featured" Type="B.Missing"',
            "unknown entity type",
        ),
        ('Extends="B.Common"', 'Extends="B.Absent"', "unknown base container"),
    ],
)
def test_invalid_resource_declaration_names_the_problem(old: str, new: str, error: str) -> None:
    model = Model(METADATA.replace(old, new))
    with pytest.raises(ValueError, match=error):
        compile_model(model, model.relationships())


def test_cyclic_container_extension_collects_each_resource_once() -> None:
    document = METADATA.replace(
        'Name="Common"><EntitySet', 'Name="Common" Extends="B.Service"><EntitySet'
    )
    document = document.replace('<EntitySet Name="Library" EntityType="B.Edition"/>', "")
    model = Model(document)
    _, report = compile_model(model, model.relationships())
    for name in ["Books.Common", "Books.Service"]:
        assert set(report["entity_containers"][name]["resources"]) == {
            "Library",
            "Featured",
            "Archive",
        }


def test_resource_retains_the_declared_navigation_target() -> None:
    declaration = '<EntitySet Name="Library" EntityType="B.Record"/>'
    binding = '<NavigationPropertyBinding Path="Related" Target="Library"/>'
    document = METADATA.replace(
        'Nullable="false"/></EntityType>',
        'Nullable="false"/><NavigationProperty Name="Related" Type="B.Record"/></EntityType>',
        1,
    )
    document = document.replace(declaration, declaration[:-2] + ">" + binding + "</EntitySet>")
    model = Model(document)
    _, report = compile_model(model, model.relationships())
    resource = report["entity_containers"]["Books.Common"]["resources"]["Library"]
    assert resource["declared_navigation_bindings"] == {"Related": "Library"}
    model = Model(document.replace(binding, binding + binding))
    with pytest.raises(ValueError, match="duplicate navigation binding Related"):
        compile_model(model, model.relationships())


BINDINGS = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Example" Alias="E">
    <EntityType Name="Account"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Contact" Type="E.Person"/>
      <NavigationProperty Name="Office" Type="E.Office" ContainsTarget="true"/>
    </EntityType>
    <EntityType Name="Office"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Contact" Type="E.Person"/>
    </EntityType>
    <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityType Name="Staff" BaseType="E.Person"/>
    <EntityType Name="Member" BaseType="E.Account"/>
    <EntityContainer Name="Api">
      <EntitySet Name="Members" EntityType="E.Member">
        <NavigationPropertyBinding Path="Contact" Target="People"/>
      </EntitySet>
      <EntitySet Name="People" EntityType="E.Person"/>
      <Singleton Name="Owner" Type="E.Member"/>
      <Singleton Name="Representative" Type="E.Staff"/>
    </EntityContainer>
  </Schema></DataServices></Edmx>"""


def compile_bindings(document: str) -> MappingReport:
    model = Model(document)
    return compile_model(model, model.relationships())[1]


@pytest.mark.parametrize(
    ("path", "target", "error"),
    [
        ("Absent", "People", "unknown navigation property"),
        ("Id", "People", "unknown navigation property"),
        ("Office", "People", "non-containment"),
        ("Contact", "Missing", "unknown navigation target"),
        ("Contact", "E.Other/People", "unknown navigation target container"),
        ("Contact", "E.Api/Missing", "unknown navigation target"),
        ("Contact", "Members", "incompatible navigation target"),
        ("Contact", "Owner", "incompatible navigation target"),
        ("Contact", "E.Api/Members/Office", "must start at a singleton"),
    ],
)
def test_invalid_bindings_rejected_without_shared_keys(path: str, target: str, error: str) -> None:
    document = BINDINGS.replace(
        'Path="Contact" Target="People"', f'Path="{path}" Target="{target}"'
    )
    with pytest.raises(ValueError, match=rf"Example.Api/Members/{path}: .*{error}"):
        compile_bindings(document)


def test_qualified_singleton_and_inherited_navigation_resolve_with_one_named_set_per_type() -> None:
    document = BINDINGS.replace(
        '<Singleton Name="Owner" Type="E.Member"/>',
        """
      <Singleton Name="Owner" Type="E.Member">
        <NavigationPropertyBinding Path="Contact" Target="E.Api/Representative"/>
      </Singleton>""",
    )
    report = compile_bindings(document)
    assert report["shared_entity_set_keys"] == {}
    account_contact = next(
        row for row in report["relationships"] if row["id"] == "Example.Account.Contact"
    )
    assert account_contact["set_bindings"] == {
        "dependent": {"Example.Api/Members": ["Example.Api/People"]}
    }
    with pytest.raises(ValueError, match="Example.Api/Owner/Contact: incompatible"):
        compile_bindings(document.replace("E.Api/Representative", "E.Api/Members"))


@pytest.mark.parametrize(
    ("path", "target", "default_applies"),
    [
        ("Contact/E.Staff", "StaffMembers", False),
        ("Office/Contact", "StaffMembers", True),
    ],
)
def test_direct_set_constraints_account_for_the_scope_of_other_bindings(
    path: str, target: str, default_applies: bool
) -> None:
    document = BINDINGS.replace(
        "</EntitySet>", f'<NavigationPropertyBinding Path="{path}" Target="{target}"/></EntitySet>'
    )
    document = document.replace(
        "</EntityContainer>",
        '<EntitySet Name="StaffMembers" EntityType="E.Staff"/></EntityContainer>',
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    account_contact = next(
        row for row in report["relationships"] if row["id"] == "Example.Account.Contact"
    )
    assert bool(account_contact.get("set_bindings")) == default_applies
    columns = {parent: child for child, parent in account_contact["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Person("@set",Id) VALUES (?,1)', ("Example.Api/StaffMembers",))
        db.execute('INSERT INTO Staff("@set",Id) VALUES (?,1)', ("Example.Api/StaffMembers",))
        insert = f"""INSERT INTO Account("@set",Id,"{columns["@set"]}","{columns["Id"]}")
                     VALUES ('Example.Api/Members',7,?,1)"""
        if default_applies:
            with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
                db.execute(insert, ("Example.Api/StaffMembers",))
        else:
            db.execute(insert, ("Example.Api/StaffMembers",))
            db.execute("""INSERT INTO Member("@set",Id) VALUES ('Example.Api/Members',7)""")
    with pytest.raises(ValueError, match="unknown navigation target Missing"):
        compile_bindings(document.replace('Target="People"', 'Target="Missing"'))


@pytest.mark.parametrize(
    ("override", "allowed"),
    [
        (None, {"People"}),
        ("", {"People", "Visitors", "Others"}),
        ('<NavigationPropertyBinding Path="Contact" Target="Visitors"/>', {"People", "Visitors"}),
        (
            '<NavigationPropertyBinding Path="Contact" Target="Representative"/>',
            {"People", "Visitors", "Others"},
        ),
        (
            '<NavigationPropertyBinding Path="Contact" Target="People"/>'
            '<NavigationPropertyBinding Path="Contact/E.Staff" Target="Visitors"/>',
            {"People", "Visitors", "Others"},
        ),
    ],
)
def test_extended_containers_preserve_only_unconditional_shared_origin_bounds(
    override: str | None, allowed: set[str]
) -> None:
    # Members and Independent share a table but retain distinct source origins.
    # Redeclaring Members narrows its type while retaining its original identity.
    xml = BINDINGS.replace(
        'Name="Members" EntityType="E.Member"', 'Name="Members" EntityType="E.Account"'
    )
    extras = """<EntitySet Name="Visitors" EntityType="E.Person"/><EntitySet Name="Others" EntityType="E.Person"/>
      <EntitySet Name="Independent" EntityType="E.Account">
        <NavigationPropertyBinding Path="Contact" Target="People"/></EntitySet>"""
    declaration = (
        ""
        if override is None
        else f'<EntitySet Name="Members" EntityType="E.Member">{override}</EntitySet>'
    )
    xml = xml.replace(
        "</EntityContainer>",
        extras
        + "</EntityContainer>"
        + f'<EntityContainer Name="Partner" Extends="E.Api">{declaration}</EntityContainer>'
        + '<EntityContainer Name="Public" Extends="E.Partner"/>',
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    rel = next(row for row in report["relationships"] if row["id"] == "Example.Account.Contact")
    cols = {parent: child for child, parent in rel["sql_columns"]}
    sources = report["entity_containers"]
    shared = sources["Example.Api"]["resources"]["Members"]["origin"]
    assert sources["Example.Public"]["resources"]["Members"]["origin"] == shared
    assert (
        sources["Example.Partner"]["resources"]["Members"]
        == sources["Example.Public"]["resources"]["Members"]
    )
    bounds = rel["set_bindings"]["dependent"]
    independent = "Example.Api/Independent"
    assert bounds[independent] == ["Example.Api/People"]
    targets = {"People", "Visitors", "Others"}
    if allowed == targets:
        assert shared not in bounds
    else:
        assert bounds[shared] == sorted("Example.Api/" + t for t in allowed)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for i, target in enumerate(sorted(targets)):
            origin = "Example.Api/" + target
            db.execute('INSERT INTO Person("@set",Id) VALUES (?,1)', (origin,))
            write = (
                f'INSERT INTO Account("@set",Id,"{cols["@set"]}","{cols["Id"]}") VALUES (?,?,?,1)'
            )
            for source, legal in ((shared, target in allowed), (independent, target == "People")):
                if legal:
                    db.execute(write, (source, i, origin))
                else:
                    with pytest.raises(sqlite3.IntegrityError):
                        db.execute(write, (source, i, origin))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(write, (shared, 99, "Example.Api/Missing"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_derived_binding_does_not_restrict_unbound_base_collection_navigation() -> None:
    xml = BINDINGS.replace(
        'Name="Contact" Type="E.Person"', 'Name="Contact" Type="Collection(E.Person)"', 1
    )
    xml = xml.replace('EntityType="E.Member">', 'EntityType="E.Account">')
    xml = xml.replace('<NavigationPropertyBinding Path="Contact" Target="People"/>', "")
    xml = xml.replace(
        "</EntityContainer>",
        """<EntitySet Name="Others" EntityType="E.Person"/>
      </EntityContainer><EntityContainer Name="Partner" Extends="E.Api">
        <EntitySet Name="Members" EntityType="E.Member">
          <NavigationPropertyBinding Path="Contact" Target="People"/></EntitySet></EntityContainer>""",
    )
    model = Model(xml)
    sql, report = compile_model(model, model.relationships())
    rel = next(row for row in report["relationships"] if row["id"] == "Example.Account.Contact")
    assert "set_bindings" not in rel
    source = rel["navigation_sources"]["Example.Account.Contact"]
    target = "dependent" if source == "principal" else "principal"
    source_cols = {field: col for col, field in rel["link_columns"][source]}
    cols = {field: col for col, field in rel["link_columns"][target]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Account("@set",Id) VALUES ('Example.Api/Members',1)""")
        db.execute(
            'INSERT INTO Person("@set",Id) VALUES (?,1),(?,1)',
            ("Example.Api/People", "Example.Api/Others"),
        )
        add = f"""INSERT INTO "{rel["link_table"]}"("{source_cols["@set"]}","{source_cols["Id"]}","{cols["@set"]}","{cols["Id"]}")
                  VALUES ('Example.Api/Members',1,?,1)"""
        db.executemany(add, [("Example.Api/People",), ("Example.Api/Others",)])
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(add, ("Example.Api/Missing",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_inherited_relative_binding_keeps_its_declaring_container_and_target_type() -> None:
    xml = BINDINGS.replace(
        'Path="Contact" Target="People"', 'Path="Contact/E.Staff" Target="People"'
    )
    xml = xml.replace(
        '<EntityContainer Name="Api">',
        '<EntityType Name="Visitor" BaseType="E.Person"/>' '<EntityContainer Name="Api">',
    )
    xml = xml.replace(
        "</EntityContainer>",
        """</EntityContainer>
      <EntityContainer Name="Partner" Extends="E.Api"><EntitySet Name="People" EntityType="E.Visitor"/></EntityContainer>""",
    )
    report = compile_bindings(xml)
    for name in ("Example.Api", "Example.Partner"):
        members = report["entity_containers"][name]["resources"]["Members"]
        binding = members["path_bindings"]["Contact/Example.Staff"]
        assert (binding["target"], binding["target_type"]) == (
            "Example.Api/People",
            "Example.Person",
        )
    with pytest.raises(ValueError, match="incompatible navigation target E.Partner/People"):
        compile_bindings(xml.replace('Target="People"', 'Target="E.Partner/People"'))


def with_binding(path: str, target: str) -> str:
    return BINDINGS.replace('Path="Contact" Target="People"', f'Path="{path}" Target="{target}"')


@pytest.mark.parametrize(
    ("path", "target", "error"),
    [
        ("Office/Missing", "People", "unknown navigation property"),
        ("Office/Id", "People", "structural member"),
        ("Office/E.Member/Contact", "People", "invalid type cast"),
        ("Contact/E.Office", "People", "invalid type cast"),
        ("E.Missing/Contact", "People", "invalid type cast"),
        ("E.Member", "People", "must end in a non-containment"),
        ("Contact/Office", "People", "cannot traverse non-containment"),
        ("Office/Contact", "Members", "incompatible navigation target"),
        ("Office/Contact", "E.Api/Owner/Missing", "unknown navigation property"),
        ("Office/Contact", "E.Api/Owner/Contact", "must be containment"),
        ("Office/Contact", "E.Api/Owner/Office", "incompatible navigation target"),
        ("Office/Contact", "E.Api/Owner/Office/Id", "structural member"),
    ],
)
def test_nested_binding_paths_must_resolve_at_both_ends(path: str, target: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        compile_bindings(with_binding(path, target))


def test_resolved_paths_use_the_final_navigation_and_canonical_names() -> None:
    doc = with_binding("Office/Contact/E.Staff", "E.Api/Owner/Team")
    doc = doc.replace(
        '<NavigationProperty Name="Office"',
        """
      <NavigationProperty Name="Team" Type="Collection(E.Staff)" ContainsTarget="true"/>
      <NavigationProperty Name="Office" """,
    )
    report = compile_bindings(doc)
    paths = report["entity_containers"]["Example.Api"]["resources"]["Members"]["path_bindings"]
    assert paths == {
        "Office/Contact/Example.Staff": {
            "navigation": "Example.Office.Contact",
            "navigation_type": "Example.Staff",
            "target": "Example.Api/Owner/Team",
            "target_type": "Example.Staff",
        }
    }


def test_collection_containment_can_be_traversed_only_on_the_source_side() -> None:
    doc = with_binding("Office/Contact", "People").replace(
        'Name="Office" Type="E.Office"', 'Name="Office" Type="Collection(E.Office)"'
    )
    paths = compile_bindings(doc)["entity_containers"]["Example.Api"]["resources"]["Members"][
        "path_bindings"
    ]
    assert paths["Office/Contact"]["navigation"] == "Example.Office.Contact"
    with pytest.raises(ValueError, match="cannot traverse collection Office"):
        compile_bindings(doc.replace('Target="People"', 'Target="E.Api/Owner/Office/Contact"'))


def test_cast_on_a_collection_of_complex_values_resolves_the_derived_member() -> None:
    doc = with_binding("Details/E.Location/Contact", "Representative")
    doc = doc.replace(
        '<EntityType Name="Account">',
        """
      <ComplexType Name="Address"><Property Name="City" Type="Edm.String"/></ComplexType>
      <ComplexType Name="Location" BaseType="E.Address">
        <NavigationProperty Name="Contact" Type="E.Person"/>
      </ComplexType>
      <EntityType Name="Account"><Property Name="Details" Type="Collection(E.Address)"/>""",
    )
    paths = compile_bindings(doc)["entity_containers"]["Example.Api"]["resources"]["Members"][
        "path_bindings"
    ]
    assert paths["Details/Example.Location/Contact"]["navigation"] == "Example.Location.Contact"
    with pytest.raises(ValueError, match="invalid type cast"):
        compile_bindings(doc.replace("Details/E.Location", "Details/E.Account"))


def test_direct_binding_can_target_a_collection_below_a_singleton_complex_property() -> None:
    doc = with_binding("Contact", "E.Api/Owner/Address/E.WithTeam/Team")
    doc = doc.replace(
        '<EntityType Name="Account">',
        """
      <ComplexType Name="Address"><Property Name="City" Type="Edm.String"/></ComplexType>
      <ComplexType Name="WithTeam" BaseType="E.Address">
        <NavigationProperty Name="Team" Type="Collection(E.Staff)" ContainsTarget="true"/>
      </ComplexType>
      <EntityType Name="Account"><Property Name="Address" Type="E.Address"/>""",
    )
    paths = compile_bindings(doc)["entity_containers"]["Example.Api"]["resources"]["Members"][
        "path_bindings"
    ]
    assert paths["Contact"] == {
        "navigation": "Example.Account.Contact",
        "navigation_type": "Example.Person",
        "target": "Example.Api/Owner/Address/Example.WithTeam/Team",
        "target_type": "Example.Staff",
    }
    with pytest.raises(ValueError, match="cannot traverse collection Address"):
        compile_bindings(
            doc.replace(
                'Name="Address" Type="E.Address"', 'Name="Address" Type="Collection(E.Address)"'
            )
        )


def test_equivalent_qualified_and_aliased_cast_paths_are_duplicate_bindings() -> None:
    doc = with_binding("Contact/E.Staff", "Representative").replace(
        "</EntitySet>",
        """
      <NavigationPropertyBinding Path="Contact/Example.Staff" Target="People"/></EntitySet>""",
    )
    with pytest.raises(ValueError, match="duplicate navigation binding Contact/Example.Staff"):
        compile_bindings(doc)


@pytest.mark.parametrize(("entry_version", "reference_version"), [("4.0", "4.01"), ("4.01", "4.0")])
def test_trailing_cast_uses_the_binding_documents_version(
    entry_version: str, reference_version: str
) -> None:
    entry = f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{entry_version}">
      <Reference Uri="types.xml"><Include Namespace="Example"/></Reference><DataServices/></Edmx>"""
    reference = with_binding("Contact/E.Staff", "People").replace(
        'Version="4.01"', f'Version="{reference_version}"'
    )
    model = Model(entry, references={"types.xml": reference})
    if reference_version == "4.0":
        with pytest.raises(ValueError, match="trailing type cast"):
            compile_model(model, model.relationships())
    else:
        _, report = compile_model(model, model.relationships())
        paths = report["entity_containers"]["Example.Api"]["resources"]["Members"]["path_bindings"]
        assert paths["Contact/Example.Staff"]["target"] == "Example.Api/People"


def test_invalid_path_recompile_preserves_the_published_recipe(tmp_path: Path) -> None:
    metadata = tmp_path / "service.edmx"
    recipe = tmp_path / "recipe"
    command = [sys.executable, "-m", "odatasql.sqlite", str(metadata), "--out", str(recipe)]
    metadata.write_text(with_binding("Office/Contact", "People"))
    subprocess.run(command, cwd=ROOT, capture_output=True, check=True)
    published = {path.name: path.read_bytes() for path in recipe.iterdir()}
    assert set(published) == {"mapping.json", "schema.sql", "schema.md", "schema.html"}
    metadata.write_text(with_binding("Office/Absent", "People"))
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 1
    assert "Example.Api/Members/Office/Absent" in result.stderr
    assert {path.name: path.read_bytes() for path in recipe.iterdir()} == published


def test_legacy_resource_names_resolve_to_their_entity_tables() -> None:
    model = Model((ROOT / "examples/catalog-v3/metadata.edmx").read_bytes())
    _, report = compile_model(model, model.relationships())
    sets = report["entity_containers"]["Example.Service"]["resources"]
    assert {name: info["table"] for name, info in sets.items()} == {
        "Items": "Item",
        "Purchases": "Purchase",
    }
