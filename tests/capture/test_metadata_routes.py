"""Exercise automatic metadata discovery, reporting, and offline compilation."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import requests

from odatasql.capture.generic import capture_service
from odatasql.http import RequestOptions
from odatasql.sqlite.recipe import compile_recipe

ROOT = "https://example.test/odata"
ENTRY = ROOT + "/$metadata"
SCHEMA = "https://example.test/schemas/types.edmx"
VALUES = "https://definitions.test/values.edmx"
TOKEN = "offline-bearer-test"
HEADER_VALUE = "offline-header-test"


def edmx(namespace: str, body: str = "", references: str = "") -> bytes:
    """Wrap independently constructed declarations in a v4 metadata document."""
    return (
        '<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">'
        f'{references}<DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" '
        f'Namespace="{namespace}">{body}</Schema></DataServices></Edmx>'
    ).encode()


def ref(uri: str, namespace: str, attributes: str = "") -> str:
    """Make an XML CSDL include with optional reference-local attributes."""
    return f'<Reference Uri="{uri}" {attributes}><Include Namespace="{namespace}"/></Reference>'


def install_transport(
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, tuple[int, bytes, str] | requests.RequestException],
    *,
    authenticated: bool = False,
) -> list[str]:
    """Send only scripted replies and verify the credential scope of each request."""
    calls = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert kwargs["allow_redirects"] is False
        assert request.method == "GET" and request.url is not None
        url = request.url
        calls.append(url)
        if authenticated and url.startswith("https://example.test/"):
            assert request.headers["Authorization"] == f"Bearer {TOKEN}"
            assert request.headers["X-Tenant"] == HEADER_VALUE
        elif not url.startswith("https://example.test/"):
            assert set(request.headers).isdisjoint({"Authorization", "Cookie", "X-Tenant"})
            assert session.trust_env is False
        if url == ROOT + "/Things?$top=0":
            reply: tuple[int, bytes, str] | requests.RequestException = (200, b'{"value":[]}', "")
        else:
            reply = replies[url]
        if isinstance(reply, requests.RequestException):
            raise reply
        status, body, link = reply
        response = requests.Response()
        response.status_code = status
        response._content = body
        if link:
            response.headers["Link"] = link
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return calls


def read_report(capture: Path) -> dict:
    """Read the full-capture metadata report."""
    return json.loads((capture / "metadata-report.json").read_bytes())


def test_full_capture_follows_references_and_links_and_compiles_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity = (
        '<EntityType Name="Thing"><Key><PropertyRef Name="Id"/></Key>'
        '<Property Name="Id" Type="Edm.Int32" Nullable="false"/>'
        '<Property Name="Location" Type="Shared.Location"/></EntityType>'
        '<EntityContainer Name="Catalog"><EntitySet Name="Things" EntityType="Example.Thing"/>'
        "</EntityContainer>"
    )
    metadata = edmx(
        "Example",
        entity,
        ref("types.edmx", "Shared", 'xml:base="../schemas/"')
        + ref("missing.edmx", "Missing")
        + ref("https://definitions.test/bad.edmx", "Bad")
        + '<Reference Uri="notes.edmx"><IncludeAnnotations TermNamespace="Notes"/></Reference>',
    )
    types = edmx(
        "Shared",
        '<ComplexType Name="Location"><Property Name="City" Type="Value.City"/></ComplexType>',
        ref(VALUES, "Value"),
    )
    values = edmx(
        "Value",
        '<TypeDefinition Name="City" UnderlyingType="Edm.String" MaxLength="80"/>',
        ref(SCHEMA, "Shared") + ref(ROOT + "/private-route", "Private"),
    )
    page = ROOT + "/?page=2"
    listing = {
        "@odata.context": ENTRY,
        "@odata.nextLink": "?page=2",
        "value": [{"name": "Shared", "kind": "Metadata", "url": SCHEMA}],
    }
    second = {"value": [{"name": "Other", "kind": "ServiceDocument", "url": "/other/"}]}
    extra = ROOT + "/extra"
    calls = install_transport(
        monkeypatch,
        {
            ENTRY: (200, metadata, f'<{SCHEMA}>; rel="describedby"'),
            ROOT + "/": (200, json.dumps(listing).encode(), '<extra>; rel="service-desc"'),
            SCHEMA: (200, types, ""),
            VALUES: (200, values, ""),
            ROOT + "/missing.edmx": (404, b"unavailable", ""),
            "https://definitions.test/bad.edmx": (200, b"<html>Sign in</html>", ""),
            ROOT + "/notes.edmx": (200, edmx("Notes", '<Term Name="Text" Type="Edm.String"/>'), ""),
            extra: (503, b"unavailable", ""),
            page: (200, json.dumps(second).encode(), ""),
            "https://example.test/other/": (200, b'{"@context":"model.json","value":[]}', ""),
            "https://example.test/other/model.json": (
                200,
                b'{"$Version":"4.01","$Reference":{"notes":{"$Include":[]}}}',
                "",
            ),
            "https://example.test/other/notes": (403, b"unavailable", ""),
        },
        authenticated=True,
    )
    out = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="full",
        delay=1,
        max_requests=40,
        request_options=RequestOptions(TOKEN, {"X-Tenant": HEADER_VALUE}),
    )
    assert calls.count(SCHEMA) == calls.count(VALUES) == 1
    assert calls.count(extra) == 3
    assert ROOT + "/private-route" not in calls
    assert calls[-1] == ROOT + "/Things?$top=0"
    report = read_report(out)
    assert report["discovery_status"] == "complete"
    checks = {check["url"]: check for check in report["checks"]}
    assert {source["kind"] for source in checks[SCHEMA]["sources"]} == {
        "edmx_reference",
        "http_link",
        "service_metadata",
    }
    assert checks[SCHEMA]["format"] == "edmx" and (out / checks[SCHEMA]["file"]).is_file()
    assert checks[VALUES]["credential_scope"] == "anonymous"
    assert checks[ROOT + "/missing.edmx"]["status"] == 404
    assert checks["https://definitions.test/bad.edmx"]["state"] == "unsupported_metadata"
    assert checks[extra]["state"] == "http_error" and len(checks[extra]["attempts"]) == 3
    assert checks["https://example.test/other/notes"]["status"] == 403
    assert checks[ROOT + "/private-route"]["reason"] == "external_link_to_service_origin"
    assert TOKEN not in json.dumps(report) and HEADER_VALUE not in json.dumps(report)

    def offline(*args: object, **kwargs: object) -> None:
        pytest.fail("Compilation must use local files")

    monkeypatch.setattr(requests.Session, "send", offline)
    recipe = tmp_path / "recipe"
    mapping = compile_recipe(out, recipe)
    assert set(mapping["input_sha256"]["references"]) == {SCHEMA, VALUES, ROOT + "/notes.edmx"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((recipe / "schema.sql").read_text(encoding="utf-8"))
        assert db.execute("SELECT Location__City FROM Thing").fetchall() == []
    (out / checks[SCHEMA]["file"]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="Captured CSDL reference differs"):
        compile_recipe(out, recipe)


def test_report_distinguishes_failed_attempts_from_pending_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = edmx("Example", references=ref("first.edmx", "First") + ref("next.edmx", "Next"))
    install_transport(
        monkeypatch,
        {
            ENTRY: (200, metadata, ""),
            ROOT + "/": (200, b'{"value":[]}', ""),
            ROOT + "/first.edmx": requests.Timeout("private diagnostic"),
        },
    )
    with pytest.raises(RuntimeError, match="Request budget reached"):
        capture_service(ROOT, tmp_path / "capture", mode="full", delay=1, max_requests=3)
    (partial,) = tmp_path.glob("capture.incomplete-*")
    report = read_report(partial)
    assert report["discovery_status"] == "incomplete"
    checks = {check["url"]: check for check in report["checks"]}
    assert checks[ROOT + "/first.edmx"]["state"] == "interrupted"
    assert checks[ROOT + "/first.edmx"]["error"] == "Timeout"
    assert checks[ROOT + "/first.edmx"]["attempts"] == [2]
    assert checks[ROOT + "/next.edmx"]["state"] == "pending"
    assert checks[ROOT + "/next.edmx"]["attempts"] == []
    assert "private diagnostic" not in json.dumps(report)


def test_full_capture_reports_unreachable_and_refused_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = edmx(
        "Example",
        references=(
            ref("slow.edmx", "Slow")
            + ref("moved.edmx", "Moved")
            + ref(f"secret.edmx?token={TOKEN}", "Secret")
        ),
    )
    calls = install_transport(
        monkeypatch,
        {
            ENTRY: (200, metadata, ""),
            ROOT + "/": (200, b'{"value":[]}', ""),
            ROOT + "/slow.edmx": requests.Timeout("private diagnostic"),
            ROOT + "/moved.edmx": (302, b"", ""),
        },
        authenticated=True,
    )
    out = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="full",
        delay=1,
        max_requests=10,
        request_options=RequestOptions(TOKEN, {"X-Tenant": HEADER_VALUE}),
    )
    checks = read_report(out)["checks"]
    by_url = {check["url"]: check for check in checks if "url" in check}
    assert calls.count(ROOT + "/slow.edmx") == 3
    assert by_url[ROOT + "/slow.edmx"]["state"] == "network_error"
    assert by_url[ROOT + "/moved.edmx"]["reason"] == "redirect_not_followed"
    assert checks[-1]["reason"] == "invalid_or_credential_bearing_url"
    assert TOKEN not in json.dumps(checks)


def test_related_service_without_context_uses_its_metadata_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    related = "https://example.test//related/"
    calls = install_transport(
        monkeypatch,
        {
            ENTRY: (200, edmx("Example"), ""),
            ROOT
            + "/": (
                200,
                b'{"value":[{"name":"Related","kind":"ServiceDocument",'
                b'"url":"https://example.test//related/"}]}',
                "",
            ),
            related: (200, b'{"d":{"EntitySets":[]}}', ""),
            related
            + "$metadata": (200, edmx("Related", references=ref("shared.edmx", "Shared")), ""),
            related + "shared.edmx": (200, edmx("Shared"), ""),
        },
    )
    out = capture_service(ROOT, tmp_path / "capture", mode="full", delay=1, max_requests=10)
    assert calls == [ENTRY, ROOT + "/", related, related + "$metadata", related + "shared.edmx"]
    assert read_report(out)["checks"][-1]["format"] == "edmx"


def test_full_dataverse_report_lists_catalog_probes_and_adapter_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definitions = (
        ROOT + "/EntityDefinitions?$select=LogicalName,EntitySetName"
        "&$expand=Attributes($select=LogicalName,AttributeTypeName)"
    )
    relationship = ROOT + "/RelationshipDefinitions?$select=MetadataId&$top=1"
    choices = ROOT + "/GlobalOptionSetDefinitions?$select=MetadataId&$top=1"
    calls = install_transport(
        monkeypatch,
        {
            ENTRY: (200, edmx("Example"), ""),
            ROOT + "/": (200, b'{"value":[]}', ""),
            definitions: (200, b'{"value":[]}', ""),
            relationship: (403, b"", ""),
            choices: (200, b'{"value":[]}', ""),
        },
    )
    out = capture_service(
        ROOT, tmp_path / "capture", mode="full", delay=1, max_requests=10, adapter="dataverse"
    )
    report = read_report(out)
    assert report["adapter_status"] == "complete"
    checks = {check["url"]: check for check in report["checks"]}
    assert checks[definitions]["sources"] == [{"kind": "adapter"}]
    assert checks[relationship]["status"] == 403
    assert checks[choices]["sources"] == [{"kind": "adapter_route", "from": ROOT + "/"}]
    assert set(checks) == set(calls)
