"""Integration checks for capture directories and reproducible command-line recipes."""

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.capture import generic
from odatasql.sqlite import recipe

ROOT = Path(__file__).resolve().parents[2]


def compile_cli(source: Path, out: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(out), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_compile_summary_counts_choice_lookup_tables(tmp_path: Path) -> None:
    out = tmp_path / "recipe"
    result = compile_cli(ROOT / "examples/dataverse-choices/capture", out)
    assert result.returncode == 0, result.stderr
    summary = json.loads((out / "mapping.json").read_bytes())["summary"]
    assert summary["sqlite_tables"] == 4
    assert summary["entity_tables"] == 1
    assert summary["sqlite_foreign_keys"] == 2
    assert "SQLite foreign keys: 2" in result.stdout
    assert "OData relationships: 0" in result.stdout
    assert "SQLite tables: 4 (1 for entity types)" in result.stdout


@pytest.mark.parametrize("version", ["v3", "v4"])
def test_capture_compile_and_rebuild(
    version: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = (ROOT / "examples" / f"catalog-{version}" / "metadata.edmx").read_bytes()
    urls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **options: object
    ) -> requests.Response:
        assert request.url is not None
        urls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        if request.url.endswith("/$metadata"):
            response.headers["Content-Type"] = "application/xml"
            response._content = metadata
        else:
            response.headers["Content-Type"] = "application/json"
            response._content = b'{"value":[]}'
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    capture = tmp_path / "capture"
    root = "https://example.test/catalog/"
    generic.main(["--service-url", root, "--out", str(capture), "--mode", "check"])
    assert urls == [root + "$metadata", root]
    out = tmp_path / "recipe"
    first = compile_cli(capture, out)
    assert first.returncode == 0, first.stderr
    ddl = (out / "schema.sql").read_bytes()
    mapping = (out / "mapping.json").read_bytes()
    diagram = (out / "schema.md").read_bytes()
    html = (out / "schema.html").read_bytes()
    report = json.loads(mapping)
    assert report["required_pragmas"] == {"foreign_keys": 1}
    assert b"<code>PRAGMA foreign_keys = 1;</code>" in html
    assert report["input_sha256"]["metadata"] == hashlib.sha256(metadata).hexdigest()
    assert report["schema_sql_sha256"] == hashlib.sha256(ddl).hexdigest()
    with closing(sqlite3.connect(tmp_path / "catalog.sqlite")) as db:
        db.executescript(ddl.decode("utf-8"))
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        expected = (
            {"Item", "Purchase"}
            if version == "v3"
            else {"Item", "Purchase", "Record", "Comment", "Item__Tags"}
        )
        if version == "v4":
            singleton = report["entity_containers"]["Example.Service"]["resources"][
                "CurrentPurchase"
            ]
            expected.add(singleton["singleton_binding"]["table"])
        assert tables == expected
        assert report["summary"]["sqlite_tables"] == len(tables)
        foreign_keys = {
            (table, row[0])
            for table in tables
            for row in db.execute(f'PRAGMA foreign_key_list("{table}")')
        }
        assert report["summary"]["sqlite_foreign_keys"] == len(foreign_keys)
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    # An existing two-file recipe upgrades in place on the next compilation.
    (out / "schema.md").unlink()
    (out / "schema.html").unlink()
    second = compile_cli(capture / "raw/metadata.xml", out, "--metadata-uri", root + "$metadata")
    assert second.returncode == 0, second.stderr
    assert (out / "schema.sql").read_bytes() == ddl
    assert (out / "mapping.json").read_bytes() == mapping
    assert (out / "schema.md").read_bytes() == diagram
    assert (out / "schema.html").read_bytes() == html
    if version == "v4":
        assert diagram == (ROOT / "examples/catalog-v4/recipe/schema.md").read_bytes()
        assert b"Missing schema inputs" in html
        include = report["unresolved_includes"][0]
        for field in ("namespace", "uri", "document"):
            assert f"<code>{include[field]}</code>".encode() in html
        assert ddl == (ROOT / "examples/catalog-v4/recipe/schema.sql").read_bytes()
        assert report["unresolved_includes"][0]["document"] == root + "$metadata"
        # Anonymous XML directories are still reproducible without a manifest.
        standalone = tmp_path / "standalone"
        (standalone / "raw").mkdir(parents=True)
        (standalone / "raw/metadata.xml").write_bytes(metadata)
        result = compile_cli(standalone, out)
        assert result.returncode == 0, result.stderr
        assert (out / "schema.html").read_bytes() == (
            ROOT / "examples/catalog-v4/recipe/schema.html"
        ).read_bytes()
        assert (out / "mapping.json").read_bytes() == (
            ROOT / "examples/catalog-v4/recipe/mapping.json"
        ).read_bytes()


CAPTURE_ROOT = "https://example.test/catalog/service"
ENTRY = b"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01" xml:base="../schemas/">
  <Reference Uri="types.xml" xml:base="shared/"><Include Namespace="Domain" Alias="D"/>
    <IncludeAnnotations TermNamespace="Domain" Qualifier="Public"/></Reference>
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalogue">
    <EntityType Name="Album"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="D.Number" Nullable="false"/></EntityType>
  </Schema></DataServices></Edmx>"""
DOMAIN = b"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Domain">
    <TypeDefinition Name="Number" UnderlyingType="Edm.Int32"/></Schema></DataServices></Edmx>"""


@pytest.mark.parametrize(
    "bad_xml", [b"<broken>", b'<?xml version="1.0" encoding="missing-charset"?><x/>']
)
def test_bad_reference_identifies_document_and_preserves_recipe(
    tmp_path: Path, bad_xml: bytes
) -> None:
    entry = tmp_path / "entry.xml"
    entry.write_bytes(ENTRY)
    reference = tmp_path / "types.xml"
    reference.write_bytes(DOMAIN)
    uri = "https://example.test/catalog/schemas/shared/types.xml"
    args = ("--metadata-uri", CAPTURE_ROOT + "/$metadata", "--reference", uri, str(reference))
    output = tmp_path / "recipe"
    assert compile_cli(entry, output, *args).returncode == 0
    before = {file.name: file.read_bytes() for file in output.iterdir()}
    reference.write_bytes(bad_xml)
    result = compile_cli(entry, output, *args)
    assert result.returncode == 1
    assert uri in result.stderr and "Traceback" not in result.stderr
    assert {file.name: file.read_bytes() for file in output.iterdir()} == before


def make_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, budget: int = 2) -> Path:
    urls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **options: object
    ) -> requests.Response:
        assert request.url is not None
        urls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response._content = {
            CAPTURE_ROOT + "/$metadata": ENTRY,
            CAPTURE_ROOT + "/": b'{"value":[]}',
        }[request.url]
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    out = tmp_path / "capture"
    args = [
        "--service-url",
        CAPTURE_ROOT,
        "--out",
        str(out),
        "--mode",
        "check",
        "--max-requests",
        str(budget),
    ]
    if budget == 1:
        with pytest.raises(SystemExit):
            generic.main(args)
        assert urls == [CAPTURE_ROOT + "/$metadata"]
        return next(tmp_path.glob("capture.incomplete-*"))
    generic.main(args)
    assert urls == [CAPTURE_ROOT + "/$metadata", CAPTURE_ROOT + "/"]
    return out


@pytest.mark.parametrize("override", [False, True])
def test_inventory_and_compiler_resolve_external_schemas_from_metadata_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    capture = make_capture(tmp_path, monkeypatch)
    (reference,) = json.loads((capture / "schema.json").read_bytes())["references"]
    assert reference["resolved_uri"] == "https://example.test/catalog/schemas/shared/types.xml"
    assert reference["attributes"]["Uri"] == "types.xml"
    assert [child["attributes"] for child in reference["children"]] == [
        {"Namespace": "Domain", "Alias": "D"},
        {"TermNamespace": "Domain", "Qualifier": "Public"},
    ]
    uri = (
        "https://mirror.test/catalog/schemas/shared/types.xml"
        if override
        else reference["resolved_uri"]
    )
    args = ["--metadata-uri", "https://mirror.test/catalog/service/$metadata"] if override else []
    domain = tmp_path / "local.xml"
    domain.write_bytes(DOMAIN)
    out = tmp_path / "recipe"
    missing = compile_cli(capture, out, *args)
    assert missing.returncode and uri in missing.stderr
    result = compile_cli(capture, out, "--reference", uri, str(domain), *args)
    assert result.returncode == 0, result.stderr
    assert json.loads((out / "mapping.json").read_bytes())["input_sha256"]["references"] == {
        uri: hashlib.sha256(DOMAIN).hexdigest()
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        db.execute("INSERT INTO Album VALUES (42)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Album VALUES ('text')")


@pytest.mark.parametrize(
    "fault",
    [
        "raw_xml",
        "sha256",
        "saved_sha256",
        "bytes",
        "saved_bytes",
        "ambiguous",
        "missing",
        "run_status",
    ],
)
def test_inconsistent_capture_never_replaces_a_published_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    capture = make_capture(tmp_path, monkeypatch)
    manifest = capture / "manifest.json"
    snapshot = json.loads(manifest.read_bytes())
    entry = snapshot["requests"][0]
    if fault == "raw_xml":
        (capture / "raw/metadata.xml").write_bytes(ENTRY + b"\n")
    elif fault == "run_status":
        snapshot["run_status"] = "unknown"
    elif fault == "ambiguous":
        snapshot["requests"].append(entry.copy())
    elif fault == "missing":
        del snapshot["requests"][0]
    else:
        entry[fault] = 0 if fault.endswith("bytes") else "0" * 64
    manifest.write_text(json.dumps(snapshot))
    out = tmp_path / "recipe"
    previous = compile_cli(ROOT / "examples/catalog-v4/metadata.edmx", out)
    assert previous.returncode == 0
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    result = compile_cli(capture, out, "--metadata-uri", "https://mirror.test/$metadata")
    assert result.returncode and "capture manifest" in result.stderr.lower()
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before


def test_manifest_selects_saved_metadata_among_retries_and_a_collection_named_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = make_capture(tmp_path, monkeypatch)
    manifest = capture / "manifest.json"
    snapshot = json.loads(manifest.read_bytes())
    entry = snapshot["requests"][0]
    snapshot["requests"].insert(0, {**entry, "status": 503, "sha256": "0" * 64})
    snapshot["requests"].append(
        {**entry, "file": None, "url": CAPTURE_ROOT + "/metadata?$top=0", "sha256": "0" * 64}
    )
    manifest.write_text(json.dumps(snapshot))
    domain = tmp_path / "types.xml"
    domain.write_bytes(DOMAIN)
    result = compile_cli(
        capture, tmp_path / "recipe", "--reference", "../schemas/shared/types.xml", str(domain)
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("old_checkpoint", "status"), [(False, "running"), (True, "incomplete")])
def test_verified_metadata_from_interrupted_capture_compiles_with_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_checkpoint: bool, status: str
) -> None:
    capture = make_capture(tmp_path, monkeypatch, budget=1)
    manifest = capture / "manifest.json"
    snapshot = json.loads(manifest.read_bytes())
    assert snapshot["run_status"] == "incomplete"
    (entry,) = snapshot["requests"]
    assert entry["file"] == "raw/metadata.xml"
    if old_checkpoint:
        entry.update(file=None, saved=None, saved_bytes=0, saved_sha256=None)
    snapshot["run_status"] = status
    manifest.write_text(json.dumps(snapshot))
    domain = tmp_path / "types.xml"
    domain.write_bytes(DOMAIN)
    result = compile_cli(
        capture, tmp_path / "recipe", "--reference", "../schemas/shared/types.xml", str(domain)
    )
    assert result.returncode == 0, result.stderr
    assert f"Capture status is {status}" in result.stderr
    out = tmp_path / "recipe"
    assert json.loads((out / "mapping.json").read_bytes())["capture_status"] == status
    assert f"Capture status: {status}." in (out / "schema.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("role", ["metadata", "reference", "relationships"])
def test_recipe_output_cannot_replace_its_source_files(tmp_path: Path, role: str) -> None:
    """Output filenames can also be valid user-supplied input filenames."""
    out = tmp_path / "recipe"
    out.mkdir()
    source = ROOT / "examples/catalog-v4/metadata.edmx"
    collision = out / "mapping.json"
    args: list[str] = []
    if role == "relationships":
        collision.write_bytes(b'{"relationships":[]}')
        args = ["--relationships", str(collision)]
    else:
        collision.write_bytes(source.read_bytes())
        if role == "metadata":
            source = collision
        else:
            args = ["--reference", "types.xml", str(collision)]
    original = collision.read_bytes()
    result = compile_cli(source, out, *args)
    assert result.returncode and "would replace input" in result.stderr
    assert str(collision) in result.stderr
    assert list(out.iterdir()) == [collision] and collision.read_bytes() == original


def test_publish_preserves_new_files_added_during_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent addition belongs with the old recipe when publication rolls back."""
    source = ROOT / "examples/catalog-v4/metadata.edmx"
    out = tmp_path / "recipe"
    recipe.compile_recipe(source, out)
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    rename = recipe.rename_directory

    def add_file_before_rename(directory: Path, destination: Path) -> None:
        if directory == out:
            (out / "notes.txt").write_bytes(b"concurrent edit")
        rename(directory, destination)

    monkeypatch.setattr(recipe, "rename_directory", add_file_before_rename)
    with pytest.raises(ValueError, match="dedicated recipe directory"):
        recipe.compile_recipe(ROOT / "examples/catalog-v3/metadata.edmx", out)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {
        **before,
        "notes.txt": b"concurrent edit",
    }


def test_compile_errors_leave_existing_files_intact(tmp_path: Path) -> None:
    out = tmp_path / "output"
    out.mkdir()
    sentinel = out / "notes.txt"
    sentinel.write_text("existing work")
    result = compile_cli(ROOT / "examples/catalog-v4/metadata.edmx", out)
    assert result.returncode != 0
    assert "dedicated recipe directory" in result.stderr
    invalid = tmp_path / "broken.xml"
    invalid.write_text("<Edmx>")
    result = compile_cli(invalid, out)
    assert result.returncode != 0
    assert "Compilation failed" in result.stderr
    assert list(out.iterdir()) == [sentinel]
    assert sentinel.read_text() == "existing work"


@pytest.mark.parametrize(
    "url",
    [
        "file:///catalog",
        "https://user:pass@example.test/root",
        "https://example.test/root?key=value",
        "https://example.test/root#frag",
    ],
)
def test_bad_service_root_rejected_before_capture(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        requests.Session, "send", lambda *a, **k: pytest.fail("unexpected HTTP request")
    )
    with pytest.raises(SystemExit) as error:
        generic.main(["--service-url", url, "--out", str(tmp_path / "capture")])
    assert error.value.code == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("index", "location"),
    [
        ("null", "expected a relationship index object"),
        ('{"relationships":[{}],"relationships":[]}', "duplicate JSON member 'relationships'"),
        (
            '{"relationships":[{"id":"r","ends":[],"constraints":[{"dependent":"A","dependent":"B","principal":"Id"}]}]}',
            "duplicate JSON member 'dependent'",
        ),
        ('{"relationships": {}}', ".relationships: expected an array"),
        ('{"relationships":[{"id":"  "}]}', ".relationships[0].id: expected a nonempty string"),
        (
            r'{"relationships":[{"id":"R\udfff"}]}',
            ".relationships[0].id: unpaired Unicode surrogate at character 1",
        ),
        (
            '{"relationships":[{"id":"R","ends":[{"type":"Example.Item","role":"item","multiplicity":"2"}],"constraints":[]}]}',
            "invalid relationship multiplicity '2'",
        ),
        ('{"relationships": [null]}', ".relationships[0]: expected an object"),
        ('{"relationships": [{"id":0}]}', ".relationships[0].id: expected a nonempty string"),
        (
            '{"relationships": [{"id":"r","ends":[{}]}]}',
            ".ends[0].role: expected a nonempty string",
        ),
        (
            '{"relationships": [{"id":"r","ends":[],"constraints":[0]}]}',
            ".constraints[0]: expected an object",
        ),
    ],
)
def test_invalid_companion_preserves_previous_recipe(
    tmp_path: Path, index: str, location: str
) -> None:
    """An invalid auto-detected index must fail before publication."""
    metadata = tmp_path / "metadata.xml"
    metadata.write_bytes((ROOT / "examples/catalog-v4/metadata.edmx").read_bytes())
    out = tmp_path / "recipe"
    assert compile_cli(metadata, out).returncode == 0
    previous = {file.name: file.read_bytes() for file in out.iterdir()}
    companion = tmp_path / "relationships.json"
    companion.write_text(index)
    result = compile_cli(metadata, out)
    assert result.returncode != 0
    assert "Compilation failed" in result.stderr and str(companion) in result.stderr
    assert location in result.stderr and "Traceback" not in result.stderr
    assert {file.name: file.read_bytes() for file in out.iterdir()} == previous


@pytest.mark.parametrize(
    "tag",
    [
        '<Annotation Term="Semantics.RelationshipId" String="Membership"/>',
        '<Annotation Term="Semantics.RelationshipId" Qualifier="Other" String="Other"/>'
        '<Annotation Term="Semantics.RelationshipId"><String>Membership</String></Annotation>',
    ],
)
def test_explicit_relationship_index_builds_a_working_foreign_key(tmp_path: Path, tag: str) -> None:
    metadata = tmp_path / "metadata.xml"
    metadata.write_text(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
        <Schema Namespace="Demo" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Shelf"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Book"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="ShelfId" Type="Edm.Int32"/>
          <NavigationProperty Name="Shelf" Type="Demo.Shelf">
            {tag}
            <ReferentialConstraint Property="ShelfId" ReferencedProperty="Id"/>
          </NavigationProperty></EntityType></Schema></DataServices></Edmx>""")
    index = tmp_path / "shelves.json"
    index.write_text(
        json.dumps(
            {
                "relationships": [
                    {
                        "id": "Membership",
                        "principal": "Shelf",
                        "dependent": "Book",
                        "ends": [
                            {"role": "Shelf", "type": "Demo.Shelf", "multiplicity": "0..1"},
                            {"role": "Book", "type": "Demo.Book", "multiplicity": "*"},
                        ],
                        "constraints": [{"principal": "Id", "dependent": "ShelfId"}],
                    }
                ]
            }
        )
    )
    out = tmp_path / "recipe"
    result = compile_cli(metadata, out, "--relationships", str(index))
    assert result.returncode == 0, result.stderr
    report = json.loads((out / "mapping.json").read_bytes())
    assert report["input_sha256"]["relationships"] == hashlib.sha256(index.read_bytes()).hexdigest()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Book(Id,ShelfId) VALUES (1,2)")
        db.execute("INSERT INTO Shelf(Id) VALUES (2)")
        db.execute("INSERT INTO Book(Id,ShelfId) VALUES (1,2)")

    previous = {file.name: file.read_bytes() for file in out.iterdir()}
    metadata.write_text(
        metadata.read_text().replace(
            tag, '<Annotation Term="Semantics.RelationshipId"><Int>1</Int></Annotation>'
        )
    )
    invalid = compile_cli(metadata, out, "--relationships", str(index))
    assert invalid.returncode != 0
    assert "Shelf: Semantics.RelationshipId requires a nonempty String" in invalid.stderr
    assert "Traceback" not in invalid.stderr
    assert {file.name: file.read_bytes() for file in out.iterdir()} == previous
