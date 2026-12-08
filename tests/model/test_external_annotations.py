"""Compile selectively imported CSDL annotations and exercise the resulting SQLite keys."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.recipe import compile_recipe

BASE = "https://catalog.example/root/$metadata"
SOURCE = "https://catalog.example/annotations/catalog.xml"
CORE = "Org.OData.Core.V1"
NS = "http://docs.oasis-open.org/odata/ns/"


def edmx(schemas: str, refs: str = "") -> str:
    return f'<edmx:Edmx xmlns:edmx="{NS}edmx" xmlns="{NS}edm" Version="4.01">{refs}<edmx:DataServices>{schemas}</edmx:DataServices></edmx:Edmx>'


def rule(term: str = CORE, extra: str = "") -> str:
    return f'<edmx:IncludeAnnotations TermNamespace="{term}" {extra}/>'


KEY = """<Annotation Term="V.AlternateKeys"><Collection><Record><PropertyValue Property="Key"><Collection>
    <Record><PropertyValue Property="Name" PropertyPath="Code"/></Record></Collection></PropertyValue>
    </Record></Collection></Annotation>"""


def entry(filters: str, *, local: str = "", include: str = "") -> str:
    refs = f'<edmx:Reference xml:base="../annotations/" Uri="catalog.xml">{include}{filters}</edmx:Reference>'
    return edmx(
        f"""<Schema Namespace="Library" Alias="Lib">
        <EntityType Name="Book"><Key><PropertyRef Name="ID"/></Key><Property Name="ID" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Code" Type="Edm.String"/>{local}</EntityType>
        <Function Name="Search"><Parameter Name="books" Type="Collection(Lib.Book)"/><ReturnType Type="Edm.Int32"/></Function>
        <EntityContainer Name="Shelf"><EntitySet Name="Books" EntityType="Lib.Book"/></EntityContainer>
        </Schema><Schema Namespace="Different" Alias="V"/>""",
        refs,
    )


def annotation_file(groups: str, extra: str = "") -> str:
    # This document assigns V to the Core vocabulary. The entry assigns V to Different.
    refs = f"""<edmx:Reference Uri="../root/$metadata"><edmx:Include Namespace="Library" Alias="T"/></edmx:Reference>
        <edmx:Reference Uri="core.xml"><edmx:Include Namespace="{CORE}" Alias="V"/></edmx:Reference>"""
    return edmx(f'<Schema Namespace="Extras">{groups}{extra}</Schema>', refs)


def group(target: str, content: str, extra: str = "") -> str:
    return f'<Annotations Target="{target}" {extra}>{content}</Annotations>'


def compile_sources(filters: str, groups: str, **kwargs: str) -> tuple[str, MappingReport]:
    model = Model(
        entry(filters, **kwargs), metadata_uri=BASE, references={SOURCE: annotation_file(groups)}
    )
    return compile_model(model, model.relationships())


@pytest.mark.parametrize(
    ("ref_type", "enforced"),
    [("V.PropertyRef", True), ("Extras.DerivedRef", True), ("T.Book", False)],
)
def test_annotation_file_resolves_record_types_in_its_own_scope(
    ref_type: str, enforced: bool
) -> None:
    typed = KEY.replace("<Record>", '<Record Type="V.AlternateKey">', 1).replace(
        "<Record>", f'<Record Type="{ref_type}">', 1
    )
    annotated = annotation_file(
        group("T.Book", typed), '<ComplexType Name="DerivedRef" BaseType="V.PropertyRef"/>'
    )
    model = Model(entry(rule()), metadata_uri=BASE, references={SOURCE: annotated})
    sql, report = compile_model(model, model.relationships())
    (mapping,) = report["alternate_keys"]
    assert mapping["source_document"] == SOURCE
    assert mapping["status"] == ("sqlite" if enforced else "application")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = """INSERT INTO Book ("@set", ID, Code) VALUES ('books', ?, 'shared')"""
        db.execute(insert, (1,))
        if enforced:
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute(insert, (2,))
        else:
            db.execute(insert, (2,))


def record_type_documents(base: str = "C.PropertyRef") -> dict[str, str]:
    """Supply an annotation and the two documents that describe its record hierarchy."""

    def include(uri: str, namespace: str, alias: str) -> str:
        return f'<edmx:Reference Uri="{uri}"><edmx:Include Namespace="{namespace}" Alias="{alias}"/></edmx:Reference>'

    key = KEY.replace(
        '<Record><PropertyValue Property="Name"',
        '<Record Type="K.LocalRef"><PropertyValue Property="Name"',
    )
    return {
        SOURCE: annotation_file(group("T.Book", key)).replace(
            "<edmx:DataServices>", include("types.xml", "Keys", "K") + "<edmx:DataServices>"
        ),
        urljoin(SOURCE, "types.xml"): edmx(
            '<Schema Namespace="Keys"><ComplexType Name="LocalRef" BaseType="B.BaseRef"/>'
            '<EntityType Name="Unrelated"/></Schema>',
            include("bases.xml", "Bases", "B"),
        ),
        urljoin(SOURCE, "bases.xml"): edmx(
            f'<Schema Namespace="Bases"><ComplexType Name="BaseRef" BaseType="{base}"/></Schema>',
            include("core.xml", CORE, "C"),
        ),
    }


def test_cli_loads_transitive_record_types_for_a_selected_annotation(tmp_path: Path) -> None:
    metadata = tmp_path / "entry.xml"
    metadata.write_text(entry(rule()), encoding="utf-8")
    out = tmp_path / "recipe"
    command = [
        sys.executable,
        "-m",
        "odatasql.sqlite",
        str(metadata),
        "--metadata-uri",
        BASE,
        "--out",
        str(out),
    ]
    references = record_type_documents()
    for uri, xml in references.items():
        path = tmp_path / uri.rsplit("/", 1)[-1]
        path.write_bytes(xml.encode())
        command.extend(["--reference", uri, str(path)])

    result = subprocess.run(command, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "mapping.json").read_bytes())
    assert list(report["entities"]) == ["Library.Book"]
    assert report["alternate_keys"][0]["status"] == "sqlite"
    assert report["input_sha256"]["references"] == {
        uri: hashlib.sha256(xml.encode()).hexdigest() for uri, xml in references.items()
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text(encoding="utf-8"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                """INSERT INTO Book ("@set", ID, Code) VALUES ('books',1,'A'),('books',2,'A')"""
            )


def test_inline_annotation_in_a_linked_entity_loads_its_record_type_documents() -> None:
    references = record_type_documents()
    typed = KEY.replace("V.AlternateKeys", CORE + ".AlternateKeys").replace(
        '<Record><PropertyValue Property="Name"',
        '<Record Type="K.LocalRef"><PropertyValue Property="Name"',
    )
    references[SOURCE] = edmx(
        f'<Schema Namespace="Library"><EntityType Name="Book"><Key><PropertyRef Name="ID"/></Key>'
        f'<Property Name="ID" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Edm.String"/>'
        f"{typed}</EntityType></Schema>",
        '<edmx:Reference Uri="types.xml"><edmx:Include Namespace="Keys" Alias="K"/></edmx:Reference>',
    )
    metadata = edmx(
        '<Schema Namespace="App"/>',
        f'<edmx:Reference Uri="{SOURCE}"><edmx:Include Namespace="Library"/></edmx:Reference>',
    )
    model = Model(metadata, metadata_uri=BASE, references=references)
    _, report = compile_model(model, model.relationships())
    assert list(report["entities"]) == ["Library.Book"]
    assert report["alternate_keys"][0]["status"] == "sqlite"


def test_filtered_annotation_leaves_its_type_documents_unused() -> None:
    with pytest.raises(ValueError) as error:
        Model(
            entry(rule(extra='Qualifier="Tablet"')),
            metadata_uri=BASE,
            references=record_type_documents(),
        )
    unused = sorted([urljoin(SOURCE, "types.xml"), urljoin(SOURCE, "bases.xml")])
    assert str(error.value) == "Unused reference document: " + ", ".join(unused)


@pytest.mark.parametrize("missing_base", [True, False], ids=["missing-base", "cyclic-base"])
def test_unresolved_record_ancestry_permits_duplicate_values(missing_base: bool) -> None:
    references = record_type_documents(base="Bases.BaseRef")
    base_uri = urljoin(SOURCE, "bases.xml")
    if missing_base:
        del references[base_uri]
    model = Model(entry(rule()), metadata_uri=BASE, references=references)
    sql, report = compile_model(model, model.relationships())
    assert report["alternate_keys"][0]["status"] == "application"
    if missing_base:
        assert {
            "document": urljoin(SOURCE, "types.xml"),
            "uri": base_uri,
            "namespace": "Bases",
        } in report["unresolved_includes"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Book ("@set", ID, Code) VALUES ('books',1,'A'),('books',2,'A')""")


def test_annotation_only_document_adds_a_set_scoped_unique_key_through_cli(tmp_path: Path) -> None:
    raw = entry(rule(extra='TargetNamespace="Library"') + rule())
    annotated = annotation_file(group("T.Shelf/Books", KEY), '<EntityType Name="Unrelated"/>')
    (tmp_path / "entry.xml").write_text(raw, encoding="utf-8")
    external = tmp_path / "annotations.xml"
    external.write_bytes(annotated.encode())
    out = tmp_path / "recipe"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "odatasql.sqlite",
            str(tmp_path / "entry.xml"),
            "--metadata-uri",
            BASE,
            "--reference",
            SOURCE,
            str(external),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "mapping.json").read_bytes())
    assert (
        report["input_sha256"]["references"][SOURCE]
        == hashlib.sha256(external.read_bytes()).hexdigest()
    )
    assert list(report["entities"]) == ["Library.Book"]
    (key,) = report["alternate_keys"]
    assert (key["source_document"], key["origin"], key["status"]) == (
        SOURCE,
        "Library.Shelf/Books",
        "sqlite",
    )
    assert report["included_annotations"] == [
        {
            "source_document": SOURCE,
            "target": "Library.Shelf/Books",
            "term": CORE + ".AlternateKeys",
            "qualifier": None,
        }
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        put = 'INSERT INTO Book ("@set", ID, Code) VALUES (?, ?, ?)'
        db.execute(put, (key["origin"], 1, "A"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(put, (key["origin"], 2, "A"))
        db.executemany(put, [("Elsewhere", 1, "A"), ("Elsewhere", 2, "A")])


@pytest.mark.parametrize("qualified", ["group", "annotation"])
def test_term_target_and_qualifier_must_all_match(qualified: str) -> None:
    filtered = rule(extra='TargetNamespace="Library" Qualifier="Regional"')
    regional = (
        group("T.Book", KEY, 'Qualifier="Regional"')
        if qualified == "group"
        else group("T.Book", KEY.replace("<Annotation ", '<Annotation Qualifier="Regional" '))
    )
    groups = (
        regional
        + group("T.Book", KEY)
        + group("Extras.Dummy", KEY, 'Qualifier="Regional"')
        + group(
            "T.Book", KEY.replace("V.AlternateKeys", "Extras.AlternateKeys"), 'Qualifier="Regional"'
        )
    )
    sql, report = compile_sources(filtered, groups)
    assert "CREATE UNIQUE INDEX" not in sql
    (selected,) = report["included_annotations"]
    assert (selected["term"], selected["target"], selected["qualifier"]) == (
        CORE + ".AlternateKeys",
        "Library.Book",
        "Regional",
    )
    (annotation,) = report["alternate_keys"]
    assert annotation["status"] == "application"


def test_nonrelational_term_keeps_document_local_aliases_in_operation_target() -> None:
    description = '<Annotation Term="V.Description" String="Find matching books"/>'
    groups = group("T.Search(Collection(T.Book))/books", description)
    sql, report = compile_sources(rule(extra='TargetNamespace="Library"'), groups)
    (selected,) = report["included_annotations"]
    assert selected["target"] == "Library.Search(Collection(Library.Book))/books"
    assert selected["term"] == CORE + ".Description"
    assert "alternate_keys" not in report
    assert "CREATE UNIQUE INDEX" not in sql


def test_absent_optional_annotation_document_records_selection_needed_to_finish_recipe() -> None:
    model = Model(entry(rule(extra='TargetNamespace="Library"')), metadata_uri=BASE)
    _, report = compile_model(model, [])
    assert report["unresolved_annotation_includes"] == [
        {
            "document": BASE,
            "uri": SOURCE,
            "term_namespace": CORE,
            "target_namespace": "Library",
            "qualifier": None,
        }
    ]
    assert "alternate_keys" not in report


def test_html_identifies_missing_annotation_input_until_supplied(tmp_path: Path) -> None:
    """Compile the same entry with and without the selected external annotation file."""
    source = tmp_path / "entry.xml"
    external = tmp_path / "annotations.xml"
    output = tmp_path / "recipe"
    source.write_text(entry(rule(extra='TargetNamespace="Library" Qualifier="Public"')))
    external.write_text(annotation_file(group("T.Book", KEY)))
    compile_recipe(source, output, metadata_uri=BASE)
    html = (output / "schema.html").read_text(encoding="utf8")
    assert "Missing annotation inputs" in html
    for value in (SOURCE, BASE, CORE, "Library", "Public", "--reference URI FILE"):
        assert f"<code>{value}</code>" in html
    compile_recipe(
        source, output, metadata_uri=BASE, references_from_files=[(SOURCE, str(external))]
    )
    assert "Missing annotation inputs" not in (output / "schema.html").read_text(encoding="utf8")


def test_filter_on_previously_included_schema_is_applied_only_once() -> None:
    include = '<edmx:Include Namespace="Extras" Alias="X"/>'
    groups = group("T.Book", KEY)
    _, filtered = compile_sources(rule(), groups, include=include)
    _, unselected = compile_sources("", groups, include=include)
    assert len(filtered["alternate_keys"]) == 1
    assert "alternate_keys" not in unselected


@pytest.mark.parametrize("direct", [False, True])
def test_dependency_filters_apply_to_its_own_types_and_shared_documents_are_used_once(
    direct: bool,
) -> None:
    include = '<edmx:Reference Uri="models.xml"><edmx:Include Namespace="Models"/></edmx:Reference>'
    source_ref = f'<edmx:Reference Uri="../annotations/catalog.xml">{rule()}</edmx:Reference>'
    main = (
        entry(rule(extra='TargetNamespace="Models"'))
        if direct
        else edmx(
            '<Schema Namespace="Library"><EntityType Name="Book"><Key><PropertyRef Name="ID"/></Key>'
            '<Property Name="ID" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Edm.String"/>'
            "</EntityType></Schema>"
        )
    )
    main = main.replace("<edmx:DataServices>", include + "<edmx:DataServices>")
    types = edmx(
        '<Schema Namespace="Models"><EntityType Name="Shop"><Key><PropertyRef Name="ID"/></Key>'
        '<Property Name="ID" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Edm.String"/>'
        "</EntityType></Schema>",
        source_ref,
    )
    groups = group("M.Shop", KEY) + group("T.Book", KEY)
    models_ref = '<edmx:Reference Uri="../root/models.xml"><edmx:Include Namespace="Models" Alias="M"/></edmx:Reference>'
    annotations = annotation_file(groups).replace(
        "<edmx:DataServices>", models_ref + "<edmx:DataServices>"
    )
    model = Model(
        main,
        metadata_uri=BASE,
        references={"https://catalog.example/root/models.xml": types, SOURCE: annotations},
    )
    sql, report = compile_model(model, [])
    (key,) = report["alternate_keys"]
    assert (key["target"], key["source_document"]) == ("Models.Shop", SOURCE)
    assert len(report["included_annotations"]) == 1
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Book (ID, Code) VALUES (1,'A'),(2,'A')")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("""INSERT INTO Shop ("@set", ID, Code) VALUES ('s',1,'A'),('s',2,'A')""")


def test_duplicate_local_and_imported_key_terms_identify_ambiguous_target() -> None:
    with pytest.raises(ValueError, match="Library.Book: duplicate Core.AlternateKeys"):
        compile_sources(
            rule(),
            group("T.Book", KEY),
            local=KEY.replace("V.AlternateKeys", CORE + ".AlternateKeys"),
        )


@pytest.mark.parametrize("attribute", ['Qualifier="x.y"', 'TargetNamespace="Bad..Name"'])
def test_invalid_filter_rejected_even_without_offline_file(attribute: str) -> None:
    with pytest.raises(ValueError, match="identifier|namespace"):
        Model(entry(rule(extra=attribute)), metadata_uri=BASE)


def dependency_with_private_annotation_filter(metadata: str) -> tuple[str, dict[str, str]]:
    """Add a model whose annotation filter targets a namespace supplied by the entry."""
    models = '<edmx:Reference Uri="models.xml"><edmx:Include Namespace="Models"/></edmx:Reference>'
    metadata = metadata.replace("<edmx:DataServices>", models + "<edmx:DataServices>")
    types = edmx(
        '<Schema Namespace="Models"><EntityType Name="Shop"/></Schema>',
        '<edmx:Reference Uri="../annotations/catalog.xml">'
        + rule(extra='TargetNamespace="Library"')
        + "</edmx:Reference>",
    )
    return metadata, {urljoin(BASE, "models.xml"): types}


def test_private_filter_does_not_consume_an_unrelated_file() -> None:
    """An ineffective selector neither requests a missing file nor consumes a supplied one."""
    metadata, references = dependency_with_private_annotation_filter(
        edmx('<Schema Namespace="Library"/>')
    )
    model = Model(metadata, metadata_uri=BASE, references=references)
    _, report = compile_model(model, model.relationships())
    assert "unresolved_annotation_includes" not in report

    references[SOURCE] = annotation_file(group("T.Book", KEY))
    with pytest.raises(ValueError, match="Unused reference document") as error:
        Model(metadata, metadata_uri=BASE, references=references)
    assert str(error.value) == "Unused reference document: " + SOURCE


def test_entry_can_select_a_file_ignored_by_its_dependency() -> None:
    """The entry's applicable selector still installs the alternate key in SQLite."""
    metadata, references = dependency_with_private_annotation_filter(
        entry(rule(extra='TargetNamespace="Library"'))
    )
    references[SOURCE] = annotation_file(group("T.Book", KEY))
    model = Model(metadata, metadata_uri=BASE, references=references)
    sql, report = compile_model(model, model.relationships())
    (key,) = report["alternate_keys"]
    assert (key["target"], key["source_document"]) == ("Library.Book", SOURCE)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Book ("@set", ID, Code) VALUES ('s',1,'A')""")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("""INSERT INTO Book ("@set", ID, Code) VALUES ('s',2,'A')""")
