"""Verify coverage reports against stored constraints and known gaps offline."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.edm import Decimal
from odatasql.sqlite.recipe import compile_recipe

CATALOG = Path(__file__).resolve().parents[2] / "examples/catalog-v4/metadata.edmx"
GAPS = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
    <EntityType Name="Gadget" OpenType="true">
      <Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Decimal" Precision="6" Scale="0" Nullable="false"/>
      <Property Name="Code" Type="Edm.String" MaxLength="3">
        <Annotation Term="Org.OData.Validation.V1.AllowedValues" Qualifier="Mobile">
          <Collection><Record><PropertyValue Property="Value" String="X"/></Record></Collection>
        </Annotation>
        <Annotation Term="Demo.Audit"/>
      </Property>
    </EntityType>
    <EntityContainer Name="Api"><EntitySet Name="Gadgets" EntityType="Demo.Gadget"/></EntityContainer>
  </Schema></DataServices>
</Edmx>"""


def covered(output: Path, report: dict) -> tuple[dict, str]:
    """Read the published coverage and check that its counts match the listed rows."""
    coverage = json.loads((output / "mapping.json").read_bytes())["coverage"]
    assert coverage == report["coverage"]
    assert coverage["version"] == 1
    assert Counter(row["status"] for row in coverage["features"]) == coverage["counts"]
    html = (output / "schema.html").read_text(encoding="utf-8")
    assert '<details id="feature-coverage"><summary>Per-feature coverage</summary>' in html
    return {(row["target"], row["feature"]): row for row in coverage["features"]}, html


def test_catalog_coverage_links_facets_and_relationships_to_generated_storage(
    tmp_path: Path,
) -> None:
    out = tmp_path / "recipe"
    rows, html = covered(out, compile_recipe(CATALOG, out))
    assert rows["Example.Record/Id", "MaxLength"]["status"] == "sqlite_enforced"
    default = rows["Example.Details/Label", "DefaultValue"]
    assert default["status"] == "loader_required"
    assert default["targets"] == [{"object": "Item", "column": "Details__Label"}]
    inferred = rows["Other.Comment.Purchase", "relationship_values"]
    assert (inferred["origin"], inferred["status"]) == ("inferred", "loader_required")
    assert rows["Other.Comment.Purchase", "referential_integrity"]["status"] == "sqlite_enforced"
    assert rows["Example.Purchase.Item", "referential_integrity"]["origin"] == "declared"
    assert rows["Example.Item", "Org.OData.Core.V1.Description"]["status"] == "metadata_only"
    assert rows["https://metadata.invalid/core.xml", "Org.OData.Core.V1"]["status"] == "unavailable"
    for term in (
        "Example.Details/Label",
        "Other.Comment.Purchase",
        "https://metadata.invalid/core.xml",
    ):
        assert f"<code>{term}</code>" in html
    assert "Loader required (" in html and "Enforced by SQLite (" in html
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text(encoding="utf-8"))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('INSERT INTO "Record" ("Id") VALUES (?)', ("x" * 41,))


def test_coverage_distinguishes_qualified_rules_from_sql_and_codec_checks(tmp_path: Path) -> None:
    metadata = tmp_path / "gaps.edmx"
    metadata.write_text(GAPS, encoding="utf-8")
    out = tmp_path / "recipe"
    rows, html = covered(out, compile_recipe(metadata, out))
    allowed = rows["Demo.Gadget/Code", "Org.OData.Validation.V1.AllowedValues"]
    assert allowed["status"] == "application_required" and allowed["qualifier"] == "Mobile"
    assert rows["Demo.Gadget", "OpenType"]["status"] == "application_required"
    assert rows["Demo.Gadget/Code", "Demo.Audit"]["status"] == "unclassified"
    assert rows["Demo.Gadget/Code", "MaxLength"]["status"] == "sqlite_enforced"
    assert rows["Demo.Gadget/Id", "key_encoding"]["status"] == "codec_validated"
    assert "Org.OData.Validation.V1.AllowedValues#Mobile" in html
    assert "Application required (" in html and "Validated by a codec (" in html
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text(encoding="utf-8"))
        db.execute(
            'INSERT INTO "Gadget" ("Id", "Code") VALUES (?, ?)', (Decimal.to_sql_key("1"), "ZZ")
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                'INSERT INTO "Gadget" ("Id", "Code") VALUES (?, ?)',
                (Decimal.to_sql_key("2"), "long"),
            )
