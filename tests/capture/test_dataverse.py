"""Exercise Dataverse metadata capture, offline compilation and localized lookup joins."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote

import pytest
import requests

from odatasql.capture.adapters.dataverse import DataverseClient, choice_definition, options
from odatasql.capture.generic import capture_service
from odatasql.cli import main as cli
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.recipe import compile_recipe, publish

ROOT = "https://org.example/api/data/v9.2"
EDMX = b"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.0"><DataServices>
<Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
<EntityType Name="apple"><Key><PropertyRef Name="id"/></Key>
<Property Name="id" Type="Edm.Int32" Nullable="false"/>
<Property Name="ripeness" Type="Edm.Int32"/><Property Name="color" Type="Edm.Int32"/>
</EntityType><EntityContainer Name="Api"><EntitySet Name="apples" EntityType="Demo.apple"/>
</EntityContainer></Schema></DataServices></Edmx>"""


def option(value: int, en: str, fr: str) -> dict:
    """Build one option in the format returned by the Dataverse metadata API."""
    return {
        "Value": value,
        "Label": {
            "LocalizedLabels@count": "2",
            "LocalizedLabels": [
                {"LanguageCode": 1033, "Label": en},
                {"LanguageCode": 1036, "Label": fr},
            ],
        },
    }


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Serve metadata only and require the same credential on every request."""
    calls: list[str] = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.url and request.url.startswith(ROOT + "/")
        assert request.headers["Authorization"] == "Bearer test-token"
        route = unquote(request.url.removeprefix(ROOT))
        calls.append(route)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        if route == "/$metadata":
            response._content = EDMX
            return response
        data: dict
        if route == "/":
            data = {"value": [{"name": "apples"}]}
        elif route.startswith("/EntityDefinitions?"):
            data = {
                "value": [
                    {
                        "LogicalName": "apple",
                        "EntitySetName": "apples",
                        "Attributes": [
                            {"LogicalName": name, "AttributeTypeName": {"Value": "PicklistType"}}
                            for name in ("ripeness", "color")
                        ],
                    }
                ]
            }
        elif route.startswith(
            "/EntityDefinitions(LogicalName='apple')/Attributes/Microsoft.Dynamics.CRM.PicklistAttributeMetadata?"
        ):
            assert "$expand=OptionSet,GlobalOptionSet" in route
            data = {
                "value": [
                    {
                        "LogicalName": "ripeness",
                        "OptionSet": {
                            "Options": [
                                option(2, "Ripe <ready>", "Mûre"),
                                option(3, "", "Trop mûre"),
                                {"Value": 7, "Label": {"LocalizedLabels": []}},
                            ]
                        },
                        "GlobalOptionSet": None,
                    },
                    {
                        "LogicalName": "color",
                        "OptionSet": None,
                        "GlobalOptionSet": {
                            "Name": "demo_colors",
                            "Options@odata.count": 1,
                            "Options": [option(2, "Red", "Rouge")],
                        },
                    },
                ]
            }
        else:
            pytest.fail(f"Unexpected request: {route}")
        response._content = json.dumps(data).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return calls


def test_choice_capture_to_offline_sqlite_and_html(tmp_path: Path, service: list[str]) -> None:
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    before = service.copy()
    assert len(before) == 4
    out = tmp_path / "recipe"
    report = compile_recipe(capture, out)
    assert service == before
    assert (
        report["input_sha256"]["choices"]
        == json.loads((capture / "manifest.json").read_bytes())["choice_sha256"]
    )
    paths = json.loads((out / "mapping.json").read_bytes())["entities"]["Demo.apple"][
        "property_targets"
    ]
    for field in ("color", "ripeness"):
        assert paths[field] == [
            {"object": "apple", "column": field},
            {"object": "@choice/values", "column": "value"},
            {"object": "@choice/labels", "column": "language"},
            {"object": "@choice/labels", "column": "label"},
        ]
    assert paths["id"] == [{"object": "apple", "column": "id"}]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text("utf-8"))
        db.execute("INSERT INTO apple VALUES (1,2,2)")
        assert db.execute(
            'SELECT property, global_option_set FROM "@choice/fields" ORDER BY property'
        ).fetchall() == [("color", "demo_colors"), ("ripeness", None)]
        rows = db.execute("""SELECT l.property, l.language, l.label FROM apple a
            JOIN "@choice/labels" l ON l.entity='Demo.apple'
            AND ((l.property='ripeness' AND l.value=a.ripeness) OR (l.property='color' AND l.value=a.color))
            ORDER BY l.property,l.language""").fetchall()
        assert rows == [
            ("color", 1033, "Red"),
            ("color", 1036, "Rouge"),
            ("ripeness", 1033, "Ripe <ready>"),
            ("ripeness", 1036, "Mûre"),
        ]
        assert db.execute(
            'SELECT value FROM "@choice/values" WHERE property=? ORDER BY value', ("ripeness",)
        ).fetchall() == [(2,), (3,), (7,)]
        assert db.execute(
            'SELECT value, language, label FROM "@choice/labels" '
            "WHERE property='ripeness' AND value IN (3,7) ORDER BY value, language"
        ).fetchall() == [(3, 1033, ""), (3, 1036, "Trop mûre")]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    html = (out / "schema.html").read_text("utf-8")
    assert "Ripe &lt;ready&gt;" in html and "Mûre (LCID 1036)" in html
    assert "3 · <em>Empty label</em> (LCID 1033), Trop mûre (LCID 1036)" in html
    assert "7 · No label supplied" in html
    assert "Global option set <code>demo_colors</code>" in html
    old = (out / "schema.sql").read_bytes()
    (capture / "choices.json").write_text("{}")
    with pytest.raises(ValueError, match="Choice metadata differs"):
        compile_recipe(capture, out)
    assert old == (out / "schema.sql").read_bytes()


@pytest.mark.parametrize(
    ("filename", "contents", "diagnostic"),
    [
        ("manifest.json", b'{"requests":[],"requests":[]}', "duplicate JSON member 'requests'"),
        (
            "choices.json",
            b'{"Demo.apple":{"color":{},"color":{}}}',
            "duplicate JSON member 'color'",
        ),
        ("manifest.json", b'{"extra":Infinity}', "invalid JSON number Infinity"),
        ("choices.json", b'{"Demo.apple":{"extra":-Infinity}}', "invalid JSON number -Infinity"),
        ("choices.json", b"{", "line 1 column 2"),
    ],
)
def test_ambiguous_or_damaged_capture_json_identifies_the_input(
    tmp_path: Path, service: list[str], filename: str, contents: bytes, diagnostic: str
) -> None:
    """A verified digest identifies the bytes but cannot validate their JSON structure."""
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    out = tmp_path / "recipe"
    compile_recipe(capture, out)
    previous = {p.name: p.read_bytes() for p in out.iterdir()}
    (capture / filename).write_bytes(contents)
    if filename == "choices.json":
        manifest = capture / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["choice_sha256"] = hashlib.sha256(contents).hexdigest()
        manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError) as error:
        compile_recipe(capture, out)
    assert str(error.value).startswith(filename + ":")
    assert diagnostic in str(error.value)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == previous


@pytest.mark.parametrize(
    ("definition", "diagnostic"),
    [
        (
            {
                "kind": "Picklist",
                "options": [{"value": 2, "labels": [{"language": 1033, "label": "a\udc00"}]}],
            },
            "labels[0].label: unpaired Unicode surrogate at character 1",
        ),
        (None, "expected a Choice definition"),
        ({"kind": "Unknown", "options": []}, "unknown Choice kind"),
        ({"kind": "Picklist", "options": [{"value": 2**31}]}, "options[0].value:"),
        ({"kind": "Status", "options": [{"value": 2, "state": 2**31}]}, "options[0].state:"),
        (
            {"kind": "State", "options": [{"value": 2, "default_status": -(2**31) - 1}]},
            "options[0].default_status:",
        ),
        (
            {
                "kind": "Picklist",
                "options": [{"value": 2, "labels": [{"language": 2**31, "label": "Ready"}]}],
            },
            "labels[0].language:",
        ),
        ({"kind": "Picklist"}, "ripeness.options: expected an array"),
        ({"kind": "Picklist", "options": [None]}, "options[0]: expected an object"),
        ({"kind": "Picklist", "options": [{}]}, "options[0].value: expected an integer"),
        ({"kind": "Picklist", "options": [{"value": 2}]}, "options[0].labels: expected an array"),
        (
            {"kind": "Picklist", "options": [{"value": 2, "labels": [{}]}]},
            "labels[0]: expected integer language and text label",
        ),
        (
            {"kind": "Picklist", "options": [], "global_option_set": 2},
            "global_option_set: expected a nonempty name",
        ),
    ],
)
def test_cli_identifies_incomplete_choice_definitions(
    tmp_path: Path,
    service: list[str],
    capsys: pytest.CaptureFixture[str],
    definition: dict | None,
    diagnostic: str,
) -> None:
    """Report the owning field for malformed offline metadata at the normal CLI entry point."""
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    raw = json.dumps({"Demo.apple": {"ripeness": definition}}).encode()
    (capture / "choices.json").write_bytes(raw)
    manifest = capture / "manifest.json"
    snapshot = json.loads(manifest.read_bytes())
    snapshot["choice_sha256"] = hashlib.sha256(raw).hexdigest()
    manifest.write_text(json.dumps(snapshot), encoding="utf-8")
    out = tmp_path / "recipe"
    with pytest.raises(SystemExit) as exit_status:
        cli(["compile", str(capture), "--out", str(out)])
    assert exit_status.value.code == 1
    error = capsys.readouterr().err
    assert "Compilation failed: Demo.apple.ripeness" in error
    assert diagnostic in error
    assert not (out / "schema.sql").exists()


@pytest.mark.parametrize("fault", ["missing_choice_files", "replacement_capture"])
def test_compile_checks_all_inputs_against_one_manifest(
    tmp_path: Path, service: list[str], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """Missing or concurrently replaced labels must not overwrite a complete recipe."""
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    out = tmp_path / "recipe"
    compile_recipe(capture, out)
    previous = {p.name: p.read_bytes() for p in out.iterdir()}
    manifest = capture / "manifest.json"
    choices = capture / "choices.json"
    snapshot = json.loads(manifest.read_bytes())
    if fault == "missing_choice_files":
        del snapshot["choice_sha256"]
        manifest.write_text(json.dumps(snapshot))
        choices.unlink()
        error = "missing its choice digest"
    else:
        # Publish a second consistent catalog immediately after the compiler reads the first manifest.
        read_bytes = Path.read_bytes

        def replace_capture(path: Path) -> bytes:
            raw = read_bytes(path)
            if path == manifest:
                choices.write_bytes(b"{}")
                snapshot["choice_sha256"] = hashlib.sha256(b"{}").hexdigest()
                manifest.write_text(json.dumps(snapshot))
            return raw

        monkeypatch.setattr(Path, "read_bytes", replace_capture)
        error = "Choice metadata differs"

    with pytest.raises(ValueError, match=error):
        compile_recipe(capture, out)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == previous


def test_generic_capture_omits_adapter_and_incomplete_enrichment_is_rejected(
    tmp_path: Path, service: list[str]
) -> None:
    out = tmp_path / "capture"
    capture_service(ROOT, out, mode="check", delay=1, max_requests=2, token="test-token")
    assert service == ["/$metadata", "/"]
    assert not (out / "choices.json").exists()
    manifest = (out / "manifest.json").read_bytes()
    with pytest.raises(RuntimeError, match="budget"):
        capture_service(
            ROOT,
            out,
            mode="check",
            delay=1,
            max_requests=2,
            token="test-token",
            adapter="dataverse",
        )
    assert (out / "manifest.json").read_bytes() == manifest
    (partial,) = tmp_path.glob("capture.incomplete-*")
    with pytest.raises(ValueError, match="incomplete choice"):
        compile_recipe(partial, tmp_path / "recipe")


@pytest.mark.parametrize("next_link", ["@odata.nextLink", "@nextLink"])
@pytest.mark.parametrize("same_route", [True, False])
def test_partial_expansion_reads_all_attribute_pages(
    tmp_path: Path,
    service: list[str],
    monkeypatch: pytest.MonkeyPatch,
    next_link: str,
    same_route: bool,
) -> None:
    """A table's second attribute page can contain an additional Choice column."""
    original = requests.Session.send
    attributes = "/EntityDefinitions(LogicalName='apple')/Attributes"
    pages = []

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        route = unquote(str(request.url)).removeprefix(ROOT)
        data: dict
        if route.startswith(attributes + "?"):
            pages.append(route)
            first = "$skiptoken" not in route
            name = "ripeness" if first else "color"
            data = {
                "value": [{"LogicalName": name, "AttributeTypeName": {"Value": "PicklistType"}}]
            }
            if first:
                data[next_link] = ROOT + attributes + "?$skiptoken=second"
            response = requests.Response()
            response.status_code = 200
            response.headers["Content-Type"] = "application/json"
        else:
            response = original(session, request)
            if not route.startswith("/EntityDefinitions?"):
                return response
            data = response.json()
            table = data["value"][0]
            table["Attributes" + next_link.replace("nextLink", "count")] = "2" if same_route else 2
            table["Attributes"] = table["Attributes"][:1]
            route = attributes if same_route else "/EntityDefinitions(alternate-key)/Attributes"
            table["Attributes" + next_link] = ROOT + route + "?$skiptoken=second"
        response._content = json.dumps(data).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    expected_pages = [attributes + "?$skiptoken=second"]
    if not same_route:
        expected_pages.insert(0, attributes + "?$select=LogicalName,AttributeTypeName")
    assert pages == expected_pages
    fields = json.loads((capture / "choices.json").read_bytes())["Demo.apple"]
    assert set(fields) == {"ripeness", "color"}


@pytest.mark.parametrize("reread_type", ["StringType", None])
def test_attribute_reread_rejects_changed_or_missing_expanded_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reread_type: str | None
) -> None:
    client = DataverseClient(ROOT, tmp_path, 1, 3)
    table = {
        "Attributes": [{"LogicalName": "color", "AttributeTypeName": {"Value": "PicklistType"}}],
        "Attributes@odata.nextLink": "/alternate-route",
    }
    reread = (
        [{"LogicalName": "color", "AttributeTypeName": {"Value": reread_type}}]
        if reread_type
        else []
    )
    monkeypatch.setattr(client, "rows", lambda path: iter(reread))
    with pytest.raises(ValueError, match=r"apple\.color: attribute changed"):
        client.attribute_inventory(table, "apple")


@pytest.mark.parametrize("is_global", [False, True])
def test_scopes_option_set_names_to_global_definitions(is_global: bool) -> None:
    attribute = {
        "LogicalName": "color",
        "OptionSet": {"IsGlobal": is_global, "Name": "demo_colors", "Options": []},
        "GlobalOptionSet": None,
    }
    assert choice_definition(attribute, "Picklist").get("global_option_set") == (
        "demo_colors" if is_global else None
    )


def test_global_choice_cannot_declare_local_scope() -> None:
    attribute = {
        "LogicalName": "color",
        "GlobalOptionSet": {"Name": "colors", "IsGlobal": False, "Options": []},
    }
    with pytest.raises(ValueError, match="color.GlobalOptionSet declares IsGlobal=false"):
        choice_definition(attribute, "Picklist")


def test_two_options_preserves_user_localized_label() -> None:
    data = {
        "LogicalName": "active",
        "OptionSet": {
            "TrueOption": {
                "Value": 1,
                "Label": {"UserLocalizedLabel": {"LanguageCode": 1033, "Label": "Yes"}},
            },
            "FalseOption": {"Value": 0, "Label": {}},
        },
    }
    assert options(data, "Boolean") == [
        {"value": 0, "labels": []},
        {"value": 1, "labels": [{"language": 1033, "label": "Yes"}]},
    ]


@pytest.mark.parametrize(
    ("false_option", "true_option", "invalid"),
    [
        ({"Value": 1}, {"Value": 0}, "FalseOption"),
        ({"Value": 0}, {"Value": 2}, "TrueOption"),
        (None, {"Value": 1}, "FalseOption"),
        ({"Value": 0}, {"Value": True}, "TrueOption"),
    ],
)
def test_boolean_capture_rejects_misassigned_labels(
    false_option: dict | None, true_option: dict, invalid: str
) -> None:
    definition = {"TrueOption": true_option}
    if false_option is not None:
        definition["FalseOption"] = false_option
    with pytest.raises(ValueError, match=f"active[.]{invalid}"):
        options({"LogicalName": "active", "OptionSet": definition}, "Boolean")


@pytest.mark.parametrize("values", [[], [0], [0, 2], [0, True], [0, 1, 1]])
def test_offline_boolean_catalog_requires_both_numeric_options(values: list[int]) -> None:
    model = Model(EDMX)
    field = {"kind": "Boolean", "options": [{"value": v, "labels": []} for v in values]}
    with pytest.raises(ValueError, match="Boolean choices require integer values 0 and 1"):
        compile_model(model, [], choices={"Demo.apple": {"ripeness": field}})


@pytest.mark.parametrize("kind", ["MultiSelectPicklist", "State", "Status", "Boolean"])
def test_discovery_requests_the_concrete_choice_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    client = DataverseClient(ROOT, tmp_path, 1, 3)
    table = {
        "LogicalName": "apple",
        "EntitySetName": "apples",
        "Attributes": [{"LogicalName": "attribute", "AttributeTypeName": {"Value": kind + "Type"}}],
    }

    def rows(path: str) -> list[dict]:
        if path.startswith("/EntityDefinitions?"):
            return [table]
        assert f"/Attributes/Microsoft.Dynamics.CRM.{kind}AttributeMetadata?" in path
        item = option(1, "Ready", "Prêt")
        definition: dict[str, object] = {"Options": [item]}
        if kind == "Boolean":
            definition = {"TrueOption": item, "FalseOption": option(0, "No", "Non")}
        definition["OptionSetType"] = "Picklist" if kind == "MultiSelectPicklist" else kind
        return [{"LogicalName": "attribute", "OptionSet": definition}]

    monkeypatch.setattr(client, "rows", rows)
    try:
        client.enrich({"entity_sets": [{"name": "apples", "entity_type": "Demo.apple"}]})
    finally:
        client.session.close()
    field = json.loads((tmp_path / "choices.json").read_bytes())["Demo.apple"]["attribute"]
    assert field["kind"] == kind
    assert field["options"][-1]["labels"][1] == {"language": 1036, "label": "Prêt"}


def test_choice_inventory_distinguishes_unmatched_sets_from_tables_without_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = DataverseClient(ROOT, tmp_path, 1, 3)
    tables: list[dict[str, object]] = [
        {"LogicalName": name, "EntitySetName": name + "s", "Attributes": []}
        for name in ("pear", "apple", "outside")
    ]
    monkeypatch.setattr(client, "rows", lambda _: iter(tables))
    schema = {
        "entity_sets": [
            {"name": name + "s", "entity_type": "Demo." + name}
            for name in ("pear", "plum", "apple")
        ]
    }
    try:
        client.enrich(schema)
        manifest = json.loads((tmp_path / "manifest.json").read_bytes())
        assert manifest["choice_inventory"] == {
            "matched_entity_sets": ["apples", "pears"],
            "unmatched_entity_sets": ["plums"],
        }
        assert json.loads((tmp_path / "choices.json").read_bytes()) == {}
        schema["entity_sets"].append({"name": "apples", "entity_type": "Other.apple"})
        with pytest.raises(ValueError, match="apples.*multiple EDMX types"):
            client.enrich(schema)
    finally:
        client.session.close()


@pytest.mark.parametrize(
    ("logical", "entity", "error"),
    [
        ("apple", "Demo.pear", "LogicalName 'apple'"),
        ("pear", "Demo.apple", "Conflicting Choice definitions for Demo.apple"),
        ("pear", "Demo.apple", None),
    ],
)
def test_distinct_dataverse_tables_require_unambiguous_choice_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logical: str, entity: str, error: str | None
) -> None:
    """Stop before publishing labels under a shared attribute route or SQLite type."""
    client = DataverseClient(ROOT, tmp_path, 1, 3)
    tables: list[dict] = [
        {"EntitySetName": "fruit_a", "LogicalName": "apple", "Attributes": []},
        {"EntitySetName": "fruit_b", "LogicalName": logical, "Attributes": []},
    ]
    tables[1]["Attributes"] = [
        {"LogicalName": "color", "AttributeTypeName": {"Value": "PicklistType"}}
    ]

    if error is None:
        tables[0]["Attributes"] = tables[1]["Attributes"]

    def rows(path: str) -> list[dict]:
        if path.startswith("/EntityDefinitions?"):
            return tables
        return [{"LogicalName": "color", "OptionSet": {"Options": []}}]

    monkeypatch.setattr(client, "rows", rows)
    schema = {
        "entity_sets": [
            {"name": "fruit_a", "entity_type": "Demo.apple"},
            {"name": "fruit_b", "entity_type": entity},
        ]
    }
    try:
        if error is None:
            client.enrich(schema)
            catalog = json.loads((tmp_path / "choices.json").read_bytes())
            assert catalog == {"Demo.apple": {"color": {"kind": "Picklist", "options": []}}}
            return
        with pytest.raises(ValueError) as failure:
            client.enrich(schema)
        message = str(failure.value)
        assert error in message and "'fruit_a' and 'fruit_b'" in message
        assert not (tmp_path / "choices.json").exists()
    finally:
        client.session.close()


def test_offline_choice_coverage_reports_unmatched_sets(
    tmp_path: Path, service: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    xml = EDMX.replace(
        b"</EntityContainer>",
        b'<EntitySet Name="unlisted" EntityType="Demo.apple"/></EntityContainer>',
    )
    monkeypatch.setattr(__name__ + ".EDMX", xml)
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    output = tmp_path / "recipe"
    compile_recipe(capture, output)
    mapping = json.loads((output / "mapping.json").read_bytes())
    assert mapping["choice_inventory"] == {
        "matched_entity_sets": ["apples"],
        "unmatched_entity_sets": ["unlisted"],
    }
    html = (output / "schema.html").read_text(encoding="utf8")
    assert "1 of 2 entity sets matched" in html
    assert "Choice coverage unknown</p><ul>\n<li><code>unlisted</code>" in html

    manifest_path = capture / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["choice_inventory"]["unmatched_entity_sets"] = ["stale"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf8")
    with pytest.raises(ValueError, match="missing unlisted; unexpected stale"):
        compile_recipe(capture, output)
    assert (output / "schema.html").read_text(encoding="utf8") == html


def test_metadata_continuation_cannot_forward_credentials_outside_the_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = DataverseClient(ROOT, tmp_path, 1, 3)
    calls = []

    def get(label: str, path: str, **kwargs: object) -> requests.Response:
        calls.append(path)
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(
            {"value": [], "@odata.nextLink": "https://other.example/EntityDefinitions?$skiptoken=1"}
        ).encode()
        return response

    monkeypatch.setattr(client, "get", get)
    try:
        with pytest.raises(ValueError, match="continuation"):
            list(client.rows("/EntityDefinitions?$select=LogicalName"))
    finally:
        client.session.close()
    assert calls == ["/EntityDefinitions?$select=LogicalName"]


@pytest.mark.parametrize(
    ("invalid", "location"),
    [
        ({"OptionSetType": "State", "Options": []}, "ripeness.OptionSetType: expected Picklist"),
        ({"IsGlobal": True, "Name": "  ", "Options": []}, "Invalid global option set name"),
        (
            {"IsGlobal": "true", "Name": "demo_options", "Options": []},
            "IsGlobal: expected a Boolean",
        ),
        (
            {
                "Options": [
                    {
                        "Value": 2,
                        "Label": {"UserLocalizedLabel": {"LanguageCode": 1033, "Label": "a\ud800"}},
                    }
                ]
            },
            r"ripeness option 2\.Label\.UserLocalizedLabel\.Label: unpaired Unicode surrogate at character 1",
        ),
        ({"Options": [{"Value": True}]}, r"ripeness\.Options\[0\]\.Value: expected an Int32"),
        ({"Options": [{"Value": 2**31}]}, r"ripeness\.Options\[0\]\.Value: Outside Int32 range"),
        (
            {"Options": [{"Value": 0}, {"Value": 0}]},
            r"ripeness\.Options\[1\]\.Value: duplicate Choice value 0",
        ),
        ({"Options": [], "Options@count": 1}, "ripeness.Options: expected 1, received 0"),
        (
            {
                "Options": [
                    {
                        "Value": 1,
                        "Label": {
                            "LocalizedLabels@odata.count": "1",
                            "LocalizedLabels": [],
                            "UserLocalizedLabel": {"LanguageCode": 1033, "Label": "Ready"},
                        },
                    }
                ]
            },
            "ripeness option 1.Label.LocalizedLabels: expected 1, received 0",
        ),
        ({"Options": {}}, "Options"),
        ({"Options": [None]}, "Options"),
        ({"Options": [{"Value": 1, "Label": []}]}, "Label"),
        ({"Options": [{"Value": 1, "Label": {"LocalizedLabels": {}}}]}, "LocalizedLabels"),
        ({"Options": [{"Value": 1, "Label": {"UserLocalizedLabel": []}}]}, "UserLocalizedLabel"),
        (
            {"Options": [{"Value": 1, "Label": {"LocalizedLabels": [{"LanguageCode": 1033}]}}]},
            r"Demo\.apple: ripeness option 1\.Label\.LocalizedLabels\[0\]\.Label: expected text for language 1033",
        ),
        (
            {"Options": [{"Value": 2, "Label": {"UserLocalizedLabel": {"Label": "Ready"}}}]},
            r"Demo\.apple: ripeness option 2\.Label\.UserLocalizedLabel\.LanguageCode: expected an Int32",
        ),
        (
            {
                "Options": [
                    {
                        "Value": 2,
                        "Label": {
                            "LocalizedLabels": [{"LanguageCode": 1033, "Label": "Ready"}],
                            "UserLocalizedLabel": {"LanguageCode": 1033, "Label": "Other"},
                        },
                    }
                ]
            },
            r"Demo\.apple: ripeness option 2\.Label\.UserLocalizedLabel: conflicting labels for language 1033",
        ),
    ],
)
def test_invalid_metadata_leaves_previous_choice_capture_intact(
    tmp_path: Path,
    service: list[str],
    monkeypatch: pytest.MonkeyPatch,
    invalid: dict,
    location: str,
) -> None:
    """A successful HTTP response can still contain unusable choice definitions."""
    out = tmp_path / "capture"

    def capture() -> None:
        capture_service(
            ROOT,
            out,
            mode="check",
            delay=1,
            max_requests=10,
            token="test-token",
            adapter="dataverse",
        )

    capture()
    before = (out / "choices.json").read_bytes()
    manifest = (out / "manifest.json").read_bytes()
    original = requests.Session.send

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        response = original(session, request)
        if "PicklistAttributeMetadata" in (request.url or ""):
            data = response.json()
            data["value"][0]["OptionSet"] = invalid
            response._content = json.dumps(data).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with pytest.raises(RuntimeError, match=location):
        capture()
    (partial,) = tmp_path.glob("capture.incomplete-*")
    assert json.loads((partial / "manifest.json").read_bytes())["run_status"] == "incomplete"
    assert not (partial / "choices.json").exists()
    assert (out / "choices.json").read_bytes() == before
    assert (out / "manifest.json").read_bytes() == manifest
    report = compile_recipe(out, tmp_path / "recipe")
    assert report["choices"]["fields"]["Demo.apple"]["color"]["global_option_set"] == "demo_colors"


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("none", None),
        ("version", "metadata changed"),
        ("extra_column", "differ from the captured inventory"),
        ("missing_column", "differ from the captured inventory"),
        ("repeat_attribute", "Duplicate Dataverse attribute definition for apple.ripeness"),
        ("conflicting_type", "Duplicate Dataverse attribute definition for apple.ripeness"),
        ("repeat_table", "Duplicate Dataverse table definition for apples"),
        ("blank_type", "apple.ripeness: missing attribute type name"),
        ("missing_set_name", "missing EntitySetName"),
        ("missing_table_logical_name", "apples: invalid table LogicalName"),
        ("missing_choice_logical_name", "Demo.apple: missing Picklist LogicalName"),
        ("invalid_set_name", "Invalid Dataverse EntitySetName"),
        ("bare_nan", "PicklistAttributeMetadata: invalid JSON number NaN"),
        ("duplicate_label", "PicklistAttributeMetadata: duplicate JSON member 'Label'"),
        ("duplicate_link", "Duplicate Dataverse continuation"),
        ("invalid_page_link", "expected a URL in @odata.nextLink"),
        ("truncated_attributes", "apple.Attributes: expected 3, received 2"),
        ("invalid_count", "expected a nonnegative Int64"),
        ("duplicate_count", "duplicate Attributes count annotations"),
        ("invalid_expansion_link", "expected a URL in Attributes@odata.nextLink"),
    ],
)
def test_choice_queries_agree_with_inventory_before_publication(
    tmp_path: Path,
    service: list[str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    error: str | None,
) -> None:
    """Reject conflicting response versions and detect column drift even without annotations."""
    out = tmp_path / "capture"

    def capture() -> None:
        capture_service(
            ROOT,
            out,
            mode="check",
            delay=1,
            max_requests=10,
            token="test-token",
            adapter="dataverse",
        )

    capture()
    original_manifest = (out / "manifest.json").read_bytes()
    original = requests.Session.send
    annotation = "Microsoft.Dynamics.CRM.globalmetadataversion"

    def send(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        response = original(session, request)
        url = request.url or ""
        if "/EntityDefinitions" in url:
            assert request.headers["Prefer"] == f'odata.include-annotations="{annotation}"'
            page = response.json()
            details = "PicklistAttributeMetadata" in url
            if details and change == "duplicate_label":
                response._content = response.content.replace(
                    b'"Label": "Red"', b'"Label": "Green", "Label": "Red"'
                )
                return response
            if change in ("none", "version"):
                page["@" + annotation] = "8" if details and change == "version" else "7"
            elif details and change == "bare_nan":
                page["extra"] = float("nan")
            elif details and change == "extra_column":
                page["value"].append({**page["value"][0], "LogicalName": "new_field"})
            elif details and change == "missing_column":
                page["value"].pop()
            elif not details and change == "blank_type":
                for attribute in page["value"][0]["Attributes"]:
                    attribute["AttributeTypeName"]["Value"] = " "
            elif not details and change == "missing_set_name":
                del page["value"][0]["EntitySetName"]
            elif not details and change == "missing_table_logical_name":
                del page["value"][0]["LogicalName"]
            elif details and change == "missing_choice_logical_name":
                del page["value"][0]["LogicalName"]
            elif not details and change == "invalid_set_name":
                page["value"][0]["EntitySetName"] = []
            elif details and change == "duplicate_link":
                page.update({"@nextLink": "?page=2", "@odata.nextLink": "?page=3"})
            elif details and change == "invalid_page_link":
                page["@odata.nextLink"] = False
            elif not details and change == "truncated_attributes":
                page["value"][0]["Attributes@odata.count"] = 3
            elif not details and change == "invalid_count":
                page["value"][0]["Attributes@count"] = True
            elif not details and change == "duplicate_count":
                page["value"][0].update({"Attributes@count": 2, "Attributes@odata.count": 2})
            elif not details and change == "invalid_expansion_link":
                page["value"][0]["Attributes@odata.nextLink"] = ""
            elif not details and change == "repeat_table":
                page["value"].append({**page["value"][0], "Attributes": []})
            elif not details and change in ("repeat_attribute", "conflicting_type"):
                attributes = page["value"][0]["Attributes"]
                duplicate = attributes[0].copy()
                if change == "conflicting_type":
                    duplicate["AttributeTypeName"] = {"Value": "StringType"}
                attributes.append(duplicate)
            response._content = json.dumps(page).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    if error is None:
        capture()
        manifest = json.loads((out / "manifest.json").read_bytes())
        assert manifest["choice_metadata_version"] == "7"
        assert manifest["run_status"] == "complete"
    else:
        with pytest.raises(RuntimeError, match=error):
            capture()
        assert (out / "manifest.json").read_bytes() == original_manifest
        (partial,) = tmp_path.glob("capture.incomplete-*")
        assert not (partial / "choices.json").exists()


@pytest.mark.parametrize("number", [-(2**31) - 1, 2**31, 2**64])
@pytest.mark.parametrize("member", ["Value", "LanguageCode"])
def test_choice_metadata_requires_int32(member: str, number: int) -> None:
    item = option(2, "Ready", "OK")
    if member == "Value":
        item["Value"] = number
    else:
        item["Label"]["LocalizedLabels"][0]["LanguageCode"] = number
    with pytest.raises(ValueError, match="Int32"):
        options({"LogicalName": "ripeness", "OptionSet": {"Options": [item]}}, "Picklist")


@pytest.mark.parametrize("encoding", ["UTF-8", "UTF-16le", "UTF-16be"])
def test_localized_text_survives_recipe_and_database_encoding(
    tmp_path: Path, encoding: str
) -> None:
    label = "Été d'été\r\n<NUL><CR>\0⛅🍎\rfin\0" + "\0" * 1200
    choice = {
        "kind": "Picklist",
        "options": [{"value": 2, "labels": [{"language": 1036, "label": label}]}],
    }
    model = Model(EDMX)
    sql, mapping = compile_model(
        model, model.relationships(), choices={"Demo.apple": {"color": choice}}
    )
    out = tmp_path / "recipe"
    publish(out, sql, mapping, model=model)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript((out / "schema.sql").read_text(encoding="utf-8"))
        assert db.execute('SELECT label FROM "@choice/labels"').fetchone() == (label,)
    html = (out / "schema.html").read_text(encoding="utf-8")
    assert "\0" not in html
    assert "&lt;NUL&gt;&lt;CR&gt;␀⛅🍎" in html


@pytest.mark.parametrize(
    ("kind", "metadata_key", "column", "caption"),
    [
        ("Status", "State", "state", "State"),
        ("State", "DefaultStatus", "default_status", "Default status reason"),
    ],
)
def test_related_choice_codes_survive_offline_compilation(
    tmp_path: Path, kind: str, metadata_key: str, column: str, caption: str
) -> None:
    """Preserve explicit zero, positive and absent related codes in both outputs."""
    attribute = {
        "LogicalName": "ripeness",
        "OptionSet": {
            "Options": [
                {**option(10, "Ready", "Prêt"), metadata_key: 0},
                {**option(20, "Archived", "Archivé"), metadata_key: 1},
                {"Value": 30},
            ]
        },
    }
    choice = choice_definition(attribute, kind)
    model = Model(EDMX)
    sql, report = compile_model(
        model, model.relationships(), choices={"Demo.apple": {"ripeness": choice}}
    )
    publish(tmp_path / "recipe", sql, report, model=model)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute(
            f'SELECT value, {column} FROM "@choice/values" ORDER BY value'
        ).fetchall() == [(10, 0), (20, 1), (30, None)]
    html = (tmp_path / "recipe/schema.html").read_text(encoding="utf-8")
    assert f"Prêt (LCID 1036) · {caption} 0" in html
    assert f"Archivé (LCID 1036) · {caption} 1" in html


def test_empty_choice_fields_remain_queryable_in_sqlite() -> None:
    model = Model(EDMX)
    catalog = {
        "Demo.apple": {
            "ripeness": {"kind": "Picklist", "options": []},
            "color": {"kind": "Picklist", "options": [{"value": 2, "labels": []}]},
        }
    }
    sql, report = compile_model(model, model.relationships(), choices=catalog)
    assert report["choices"]["fields_table"] == "@choice/fields"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("""
            SELECT f.property, f.kind, count(v.value) FROM "@choice/fields" f
            LEFT JOIN "@choice/values" v USING (entity, property)
            WHERE f.entity='Demo.apple' GROUP BY f.property, f.kind ORDER BY f.property
        """).fetchall() == [("color", "Picklist", 1), ("ripeness", "Picklist", 0)]
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute(
                """INSERT INTO "@choice/values" (entity, property, value) VALUES ('Demo.apple','unknown',1)"""
            )


@pytest.mark.parametrize(
    ("options", "diagnostic"),
    [
        ([{"value": 2, "labels": []}] * 2, "duplicate Choice value 2"),
        (
            [{"value": 2, "labels": [{"language": 1033, "label": "Ripe"}] * 2}],
            "duplicate language 1033 for Choice value 2",
        ),
    ],
)
def test_offline_compiler_rejects_duplicate_lookup_keys(
    options: list[dict], diagnostic: str
) -> None:
    """Fail compilation before emitting conflicting lookup rows."""
    model = Model(EDMX)
    catalog = {"Demo.apple": {"ripeness": {"kind": "Picklist", "options": options}}}
    with pytest.raises(ValueError, match=rf"Demo\.apple\.ripeness: {diagnostic}"):
        compile_model(model, model.relationships(), choices=catalog)


def test_choice_lookup_constraints_apply_to_direct_sql_writes() -> None:
    """Reject unknown kinds and mutually exclusive related codes on direct writes."""
    model = Model(EDMX)
    catalog = {"Demo.apple": {"ripeness": {"kind": "Status", "options": []}}}
    sql, _ = compile_model(model, model.relationships(), choices=catalog)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("""UPDATE "@choice/fields" SET kind='Unknown'""")
        insert = """INSERT INTO "@choice/values" VALUES ('Demo.apple','ripeness',?,?,?)"""
        db.execute(insert, (1, 0, None))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(insert, (2, 0, 0))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute("""UPDATE "@choice/values" SET default_status=1""")
        assert db.execute('SELECT kind FROM "@choice/fields"').fetchall() == [("Status",)]
        assert db.execute('SELECT state, default_status FROM "@choice/values"').fetchall() == [
            (0, None)
        ]


def test_lookup_tables_enforce_int32_limits(tmp_path: Path, service: list[str]) -> None:
    capture = capture_service(
        ROOT,
        tmp_path / "capture",
        mode="check",
        delay=1,
        max_requests=10,
        token="test-token",
        adapter="dataverse",
    )
    output = tmp_path / "recipe"
    compile_recipe(capture, output)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((output / "schema.sql").read_text("utf-8"))
        value = """INSERT INTO "@choice/values" (entity, property, value) VALUES ('Demo.apple','ripeness',?)"""
        label = """INSERT INTO "@choice/labels" VALUES ('Demo.apple','ripeness',2,?,'test')"""
        for insert in (value, label):
            for bound in (-(2**31), 2**31 - 1):
                db.execute(insert, (bound,))
            for invalid in (-(2**31) - 1, 2**31):
                with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                    db.execute(insert, (invalid,))


def test_choice_without_entity_storage_keeps_its_scoped_lookup_and_reports_the_gap(
    tmp_path: Path,
) -> None:
    model = Model(EDMX)
    choice = {
        "kind": "Picklist",
        "options": [{"value": 1, "labels": [{"language": 1033, "label": "Ready"}]}],
    }
    catalog = {"Demo.apple": {"missing": choice, "color": choice}, "Demo.absent": {"other": choice}}
    sql, mapping = compile_model(model, model.relationships(), choices=catalog)
    assert mapping["choices"]["unmapped_fields"] == {
        "Demo.apple": ["missing"],
        "Demo.absent": ["other"],
    }
    publish(tmp_path, sql, mapping, model=model)
    html = (tmp_path / "schema.html").read_text(encoding="utf-8")
    for field in ("missing", "other"):
        row = html.split(f"<tr><td><code>{field}</code>", 1)[1].split("</tr>", 1)[0]
        assert "No mapped entity column for this Choice." in row
        assert "Ready" in row and "Query selected labels" not in row
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute(
            'SELECT entity, property FROM "@choice/labels" ORDER BY entity, property'
        ).fetchall() == [
            ("Demo.absent", "other"),
            ("Demo.apple", "color"),
            ("Demo.apple", "missing"),
        ]


@pytest.mark.parametrize(
    ("kind", "actual", "expected"),
    [
        ("Picklist", "Edm.String", "INTEGER"),
        ("MultiSelectPicklist", "Edm.Int32", "TEXT"),
    ],
)
def test_incompatible_choice_column_keeps_labels_without_a_lookup_edge(
    tmp_path: Path, kind: str, actual: str, expected: str
) -> None:
    model = Model(
        EDMX.replace(b'Name="color" Type="Edm.Int32"', f'Name="color" Type="{actual}"'.encode())
    )
    choice = {
        "kind": kind,
        "options": [{"value": 1, "labels": [{"language": 1033, "label": "Red"}]}],
    }
    sql, report = compile_model(
        model, model.relationships(), choices={"Demo.apple": {"color": choice}}
    )
    publish(tmp_path, sql, report, model=model)
    saved = json.loads((tmp_path / "mapping.json").read_bytes())
    location = saved["choices"]["storage"]["Demo.apple"]["color"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        (actual_type,) = db.execute(
            "SELECT type FROM pragma_table_xinfo(?) WHERE name=?",
            (location["table"], location["column"]),
        ).fetchone()
    assert saved["entities"]["Demo.apple"]["property_targets"]["color"] == [
        {"object": location["table"], "column": location["column"]}
    ]
    assert location["type_mismatch"] == {"expected": expected, "actual": actual_type}
    html = (tmp_path / "schema.html").read_text(encoding="utf-8")
    assert f"Choice lookup requires <code>{expected}</code>" in html
    assert "Red (LCID 1033)" in html and "Query selected labels" not in html
    assert "Demo.apple.color Choice lookup" not in (tmp_path / "schema.md").read_text(
        encoding="utf-8"
    )
