"""Search local OData metadata."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from odatasql.inspect import inspect_metadata

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("version", ["v3", "v4"])
def test_metadata_search(version: str) -> None:
    result = inspect_metadata(
        (ROOT / f"examples/catalog-{version}/metadata.edmx").read_bytes(),
        tag="EntityType",
        name="Item",
    )
    assert len(result["matches"]) == 1
    assert result["element_counts"]["EntitySet"] == len(result["sets"])
    assert len(result["types"]) == result["element_counts"]["EntityType"]
    assert "Example.Item" in result["types"]
    items = next(resource for resource in result["sets"] if resource["name"] == "Items")
    assert items["entity_type"] == "Example.Item"
    if version == "v4":
        assert "Other.Comment" in result["types"]
        assert result["singletons"] == [
            {
                "container": "Example.Service",
                "name": "CurrentPurchase",
                "type": "E.Purchase",
                "entity_type": "Example.Purchase",
            }
        ]
    else:
        assert result["singletons"] == []


def test_deep_annotations_preserve_match_paths_and_document_order() -> None:
    depth = sys.getrecursionlimit() + 10
    xml = (
        '<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>'
        '<Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">'
        '<Term Name="Deep" Type="Edm.Boolean"><Annotation Term="Demo.Deep">'
        + "<Not>" * depth
        + "<Bool>true</Bool>"
        + "</Not>" * depth
        + '</Annotation><Annotation Term="Demo.Deep"><Bool>false</Bool></Annotation>'
        "</Term></Schema></DataServices></Edmx>"
    )
    report = inspect_metadata(xml, tag="Bool")
    deep, shallow = report["matches"]
    assert deep["path"] == ["Schema", "Deep", "Annotation", *(["Not"] * depth), "Bool"]
    assert shallow["path"] == ["Schema", "Deep", "Annotation", "Bool"]
    assert report["element_counts"]["Not"] == depth


def test_inspect_capture_verifies_metadata_before_reporting_types(tmp_path: Path) -> None:
    """A changed capture fails inspection while explicitly supplied XML remains inspectable."""
    capture = tmp_path / "capture"
    shutil.copytree(ROOT / "examples/dataverse-choices/capture", capture)
    manifest = capture / "manifest.json"
    snapshot = json.loads(manifest.read_bytes())
    snapshot["run_status"] = "incomplete"
    manifest.write_text(json.dumps(snapshot), encoding="utf-8")
    command = [sys.executable, "-m", "odatasql", "inspect"]
    valid = subprocess.run([*command, str(capture)], cwd=ROOT, capture_output=True, check=True)
    assert json.loads(valid.stdout)["capture_status"] == "incomplete"
    xml = capture / "raw/metadata.xml"
    xml.write_bytes(xml.read_bytes() + b"\n")
    changed = subprocess.run([*command, str(capture)], cwd=ROOT, capture_output=True)
    assert changed.returncode == 1 and not changed.stdout
    assert b"Metadata differs" in changed.stderr
    direct = subprocess.run([*command, str(xml)], cwd=ROOT, capture_output=True, check=True)
    assert json.loads(direct.stdout)["types"] == ["Demo.apple"]
