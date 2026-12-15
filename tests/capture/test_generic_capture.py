"""Exercise service discovery and capture publication with simulated HTTP responses."""

import json
from pathlib import Path

import pytest
import requests

from odatasql.capture import generic
from odatasql.capture.json_input import decode_capture_json
from odatasql.capture.service_document import advertised_resources
from odatasql.sqlite.recipe import compile_recipe

FIXTURES = Path(__file__).resolve().parents[2] / "examples"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b'{"d":{"EntitySets":["Items"]}}', [{"name": "Items", "kind": "EntitySet"}]),
        (b'{"value":[]}', []),
        (b'{"d":{"EntitySets":["Items"],"EntitySets":[]}}', None),
        (b'{"value":[{"name":"Items","name":"Purchases"}]}', None),
        (b'{"value":[{"name":"Items"},{}]}', None),
        (
            b'<service xmlns="http://www.w3.org/2007/app"><workspace><collection href="Items"/>'
            b'<collection href="Archive"/></workspace></service>',
            [{"kind": "EntitySet", "url": "Items"}, {"kind": "EntitySet", "url": "Archive"}],
        ),
        (
            b'<service xmlns="http://www.w3.org/2007/app"><workspace>'
            b'<title xmlns="http://www.w3.org/2005/Atom">Catalog</title>'
            b"</workspace></service>",
            [],
        ),
        (b"<html>Sign in</html>", None),
    ],
)
def test_service_resource_listings(body: bytes, expected: list[dict] | None) -> None:
    assert advertised_resources(body) == expected


def test_json_decoder_depth_failure_reports_source_and_leaves_listing_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python JSON decoders have different platform and version-specific depth limits."""

    def exhausted(*args: object, **kwargs: object) -> object:
        raise RecursionError("decoder stack exhausted")

    monkeypatch.setattr(json, "loads", exhausted)
    with pytest.raises(ValueError, match="choices.json: JSON nesting exceeds the decoder limit"):
        decode_capture_json(b"[[]]", "choices.json")
    assert advertised_resources(b'{"value":[]}') is None


def test_json_resource_urls_follow_the_nearest_context() -> None:
    listing = {
        "@odata.context": "../catalog/$metadata",
        "value": [
            {"name": "Apples", "url": "fruit/red"},
            {"name": "Sales", "@context": "archive/$metadata", "url": "sales"},
            {"name": "Other", "url": "https://other.test/api/records"},
        ],
    }
    resources = advertised_resources(
        json.dumps(listing).encode(), document_url="https://fruit.test/api/"
    )
    assert resources is not None
    assert [(r["url"], r["resolved_url"]) for r in resources] == [
        ("fruit/red", "https://fruit.test/catalog/fruit/red"),
        ("sales", "https://fruit.test/catalog/archive/sales"),
        ("https://other.test/api/records", "https://other.test/api/records"),
    ]


def test_inventory_preserves_annotation_strings_and_namespace_changes() -> None:
    xml = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog">
        <Annotations Target="Catalog.Item">
          <Annotation Term="Catalog.Label"><String>  padded  </String></Annotation>
          <Annotation Term="Catalog.Gap"><String>   </String></Annotation>
        </Annotations>
        <x:Property xmlns:x="urn:example:extension"> before <x:Note/> after <Property xmlns=""/> </x:Property>
        <x:Box xmlns:x="urn:example:extension" xml:space="preserve"> <x:Nest> <x:Leaf/> </x:Nest>
          <x:Reset xml:space="default"> <x:Leaf/> </x:Reset> </x:Box>
      </Schema></DataServices></Edmx>"""
    (schema,) = generic.inventory(xml)["schemas"]
    assert schema["namespace"] == "http://docs.oasis-open.org/odata/ns/edm"
    assert "text" not in schema
    annotations, prop, box = schema["children"]
    assert [a["children"][0]["text"] for a in annotations["children"]] == ["  padded  ", "   "]
    assert "namespace" not in annotations
    assert prop["kind"] == "Property" and prop["namespace"] == "urn:example:extension"
    assert prop["text"] == " before "
    note, plain = prop["children"]
    assert note == {"kind": "Note", "attributes": {}, "tail": " after "}
    assert plain == {"kind": "Property", "namespace": "", "attributes": {}, "tail": " "}
    nest, reset = box["children"]
    assert nest["text"] == nest["children"][0]["tail"] == " "
    assert "text" not in reset and "tail" not in reset["children"][0]
    assert reset["tail"] == " "


@pytest.mark.parametrize(
    ("version", "listing"),
    [
        ("v3", "atom"),
        ("v3", "missing_workspace"),
        ("v3", "json"),
        ("v4", "json"),
        ("v4", "ambiguous"),
        ("v3", "unknown_encoding"),
        ("v4", "@odata.nextLink"),
        ("v4", "@nextLink"),
        ("v3", "odata.nextLink"),
        ("v3", "__next"),
    ],
)
def test_full_survey(
    version: str, listing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (FIXTURES / f"catalog-{version}" / "metadata.edmx").read_bytes()
    extension = b'<Schema xmlns="urn:example:extension" Namespace="Extension"><EntityType Name="Foreign"/></Schema>'
    body = body.replace(b"</edmx:DataServices>", extension + b"</edmx:DataServices>")
    calls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert kwargs["allow_redirects"] is False
        assert "Authorization" not in request.headers
        assert request.url is not None
        calls.append(request.url)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        if request.url.endswith("$metadata"):
            response._content = body
        elif request.url.endswith("/") and listing == "atom":
            response.headers["Content-Type"] = "application/atomsvc+xml"
            response._content = b"""<service xmlns="http://www.w3.org/2007/app" xml:base="../">
                <workspace xml:base="collections/"><collection xml:base="live/" href="Items"/></workspace>
                <workspace><collection href="Archive"/><collection href="https://archive.example/Old"/></workspace>
                </service>"""
        elif request.url.endswith("/") and listing == "missing_workspace":
            response.headers["Content-Type"] = "application/atomsvc+xml"
            response._content = b'<service xmlns="http://www.w3.org/2007/app"/>'
        elif request.url.endswith("/") and listing.endswith("nextLink"):
            response._content = json.dumps(
                {"value": [{"name": "Items"}], listing: "?page=2"}
            ).encode()
        elif request.url.endswith("/") and listing == "__next":
            response._content = b'{"d":{"EntitySets":["Items"],"__next":"?page=2"}}'
        elif request.url.endswith("/") and listing == "unknown_encoding":
            response._content = b'<?xml version="1.0" encoding="unknown-charset"?><service/>'
        elif request.url.endswith("/") and listing == "ambiguous":
            response._content = b'{"value":[{"name":"Items"}],"value":[]}'
        elif request.url.endswith("/"):
            response._content = b'{"value":[{"name":"Items","url":"Items"},{"name":"Latest","kind":"Singleton","url":"Latest"}]}'
        else:
            response._content = b'{"value":[]}'
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    root = "https://example.test/nested/catalog"
    out = tmp_path / "run"
    generic.main(["--service-url", root + "/$metadata", "--out", str(out)])
    assert calls[:2] == [root + "/$metadata", root + "/"]
    extras = []
    if version == "v4":
        extras.append("https://metadata.invalid/core.xml")
    if listing.endswith("nextLink") or listing == "__next":
        extras.append(root + "/?page=2")
    assert calls[2:][: len(extras)] == extras
    probes = calls[2 + len(extras) :]
    assert len(probes) == 4
    assert all(u.startswith(root + "/") and "$top=0" in u for u in probes)
    assert any("$expand=Item" in u for u in calls)
    assert (out / "raw/metadata.xml").read_bytes() == body
    assert json.loads((out / "manifest.json").read_text())["run_status"] == "complete"
    assert json.loads((out / "summary.json").read_text())["declared_sets"] == 2
    schemas = json.loads((out / "schema.json").read_text())["schemas"]
    assert "ReferentialConstraint" in json.dumps(schemas)
    captured = json.loads((out / "schema.json").read_bytes())
    summary = json.loads((out / "summary.json").read_bytes())
    resources = summary["advertised_resources"]
    if listing in ("ambiguous", "missing_workspace", "unknown_encoding"):
        assert resources is None
        assert all("listed_in_service_document" not in probe for probe in summary["probes"])
    elif listing.endswith("nextLink") or listing == "__next":
        assert summary["service_document_has_continuation"] is True
        assert [resource["name"] for resource in resources] == ["Items"]
        probes_by_name = {probe["name"]: probe for probe in summary["probes"]}
        assert probes_by_name["Items"]["listed_in_service_document"] is True
        assert "listed_in_service_document" not in probes_by_name["Purchases"]
    elif listing == "atom":
        assert [(r["url"], r["resolved_url"]) for r in resources] == [
            ("Items", "https://example.test/nested/collections/live/Items"),
            ("Archive", "https://example.test/nested/Archive"),
            ("https://archive.example/Old", "https://archive.example/Old"),
        ]
        assert all("listed_in_service_document" not in probe for probe in summary["probes"])
    else:
        assert resources[0]["resolved_url"] == root + "/Items"
        assert [resource["kind"] for resource in resources] == ["EntitySet", "Singleton"]
        listed = {probe["name"]: probe["listed_in_service_document"] for probe in summary["probes"]}
        assert listed == {"Items": True, "Purchases": False}
    assert all(schema["attributes"]["Namespace"] != "Extension" for schema in schemas)
    report = compile_recipe(out, tmp_path / "recipe")
    assert "Extension.Foreign" not in report["entities"]
    count = json.loads((out / "summary.json").read_bytes())["declared_singletons"]
    if version == "v4":
        assert count == 1
        (singleton,) = captured["singletons"]
        assert singleton["declaration"] == "Example.Service/CurrentPurchase"
        assert singleton["entity_type"] == "Example.Purchase" and singleton["navigation"] == [
            "Item"
        ]
        assert not any("/CurrentPurchase" in url for url in calls)
        assert len(schemas) == 2
        assert "Singleton" in json.dumps(schemas)
    else:
        assert count == 0 and captured["singletons"] == []


def test_extension_only_envelope_requires_a_supported_csdl_schema() -> None:
    xml = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
        <Schema xmlns="urn:example:extension"><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm"
        Namespace="Nested"/></Schema></DataServices></Edmx>"""
    with pytest.raises(ValueError, match="no supported XML CSDL schemas"):
        generic.inventory(xml)


@pytest.mark.parametrize("lock", ["transient", "persistent", "occupied"])
def test_capture_publication_preserves_both_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock: str
) -> None:
    out = tmp_path / "capture"
    staging = tmp_path / "capture.incomplete"
    for directory, contents in ((out, "previous"), (staging, "current")):
        directory.mkdir()
        (directory / "manifest.json").write_text(contents)

    rename = Path.rename
    attempts = 0

    def lock_staging(source: Path, destination: Path) -> Path:
        nonlocal attempts
        if source == staging:
            attempts += 1
            if lock == "occupied":
                destination.mkdir()
                raise FileExistsError(destination)
            if attempts == 1 or lock == "persistent":
                error = PermissionError("capture locked")
                error.winerror = 32
                raise error
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", lock_staging)
    monkeypatch.setattr("time.sleep", lambda _: None)
    if lock == "transient":
        generic.publish(staging, out)
        assert attempts == 2
        assert (out / "manifest.json").read_text() == "current"
        (backup,) = tmp_path.glob("capture.previous-*")
        assert (backup / "manifest.json").read_text() == "previous"
    elif lock == "persistent":
        with pytest.raises(PermissionError, match="capture locked"):
            generic.publish(staging, out)
        assert 1 < attempts <= 10
        assert (staging / "manifest.json").read_text() == "current"
        assert (out / "manifest.json").read_text() == "previous"
    else:
        with pytest.raises(OSError, match="Previous capture retained") as failure:
            generic.publish(staging, out)
        (backup,) = tmp_path.glob("capture.previous-*")
        assert str(backup) in str(failure.value)
        assert (backup / "manifest.json").read_text() == "previous"
        assert (staging / "manifest.json").read_text() == "current"
        assert list(out.iterdir()) == []


@pytest.mark.parametrize("interrupt_at", ["after backup", "before install", "after install"])
def test_cancelled_capture_publication_preserves_a_usable_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt_at: str
) -> None:
    out = tmp_path / "capture"
    staging = tmp_path / "staging"
    for path, contents in ((out, b"previous"), (staging, b"current")):
        path.mkdir()
        (path / "manifest.json").write_bytes(contents)
    rename = Path.rename

    def interrupt(source: Path, destination: Path) -> Path:
        if source == staging and interrupt_at == "before install":
            raise KeyboardInterrupt
        result = rename(source, destination)
        if (source == out and interrupt_at == "after backup") or (
            source == staging and interrupt_at == "after install"
        ):
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        generic.publish(staging, out)
    if interrupt_at == "after install":
        (backup,) = tmp_path.glob("capture.previous-*")
        assert (backup / "manifest.json").read_bytes() == b"previous"
        assert (out / "manifest.json").read_bytes() == b"current"
    else:
        assert (out / "manifest.json").read_bytes() == b"previous"
        assert (staging / "manifest.json").read_bytes() == b"current"


def test_failed_bearer_refresh_preserves_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    out = tmp_path / "run"
    out.mkdir()
    (out / "manifest.json").write_text("{}")
    monkeypatch.setattr("sys.stdin", io.StringIO("example-token"))
    monkeypatch.setattr("time.sleep", lambda _: None)

    def denied(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.headers["Authorization"] == "Bearer example-token"
        response = requests.Response()
        response.status_code = 401
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "send", denied)
    with pytest.raises(SystemExit):
        generic.main(["--service-url", "https://example.test", "--token-stdin", "--out", str(out)])
    assert (out / "manifest.json").read_text() == "{}"
    manifest = next(tmp_path.glob("run.incomplete-*/manifest.json")).read_text()
    assert "example-token" not in manifest
    assert json.loads(manifest)["run_status"] == "incomplete"
