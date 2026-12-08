"""Verify coverage reports against stored constraints and known gaps offline."""

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.cli import main
from odatasql.edm import Decimal
from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.strict import StrictCoverageError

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
STRICT_MODEL = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
  <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
    <EntityType Name="Parent">
      <Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    </EntityType>
    <EntityType Name="Child">
      <Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="ParentId" Type="Edm.Int32" Nullable="false"/>
      <Property Name="Label" Type="Edm.String" MaxLength="3" Nullable="true">
        <Annotation Term="Org.OData.Core.V1.Description" String="An optional label"/>
      </Property>
      <NavigationProperty Name="Parent" Type="Demo.Parent" Nullable="false">
        <ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>
      </NavigationProperty>
    </EntityType>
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


def test_strict_compile_accepts_a_model_with_sqlite_enforcement(tmp_path: Path) -> None:
    metadata = tmp_path / "strict.edmx"
    metadata.write_text(STRICT_MODEL, encoding="utf-8")
    ordinary, strict = tmp_path / "ordinary", tmp_path / "strict"
    compile_recipe(metadata, ordinary)
    main(["compile", str(metadata), "--strict", "--out", str(strict)])
    for output in ("schema.sql", "mapping.json", "schema.html", "schema.md"):
        assert (strict / output).read_bytes() == (ordinary / output).read_bytes()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((strict / "schema.sql").read_text(encoding="utf-8"))
        db.execute('INSERT INTO "Parent" VALUES (1)')
        db.execute('INSERT INTO "Child" ("Id", "ParentId", "Label") VALUES (1, 1, NULL)')
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute('INSERT INTO "Child" ("Id", "ParentId") VALUES (2, 999)')
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute('INSERT INTO "Child" ("Id", "ParentId", "Label") VALUES (3, 1, "long")')


def test_strict_compile_reports_exact_paths_and_keeps_published_recipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    metadata = tmp_path / "gaps.edmx"
    metadata.write_text(GAPS, encoding="utf-8")
    output = tmp_path / "recipe"
    compile_recipe(metadata, output)
    before = {file.name: file.read_bytes() for file in output.iterdir()}
    with pytest.raises(StrictCoverageError) as exc:
        compile_recipe(metadata, tmp_path / "new-recipe", strict=True)
    assert not (tmp_path / "new-recipe").exists()
    assert {(gap.path, gap.status) for gap in exc.value.gaps} == {
        ("Demo.Gadget/@OpenType", "application_required"),
        ("Demo.Gadget/Code/@Org.OData.Validation.V1.AllowedValues#Mobile", "application_required"),
        ("Demo.Gadget/Code/@Demo.Audit", "unclassified"),
        ("Demo.Gadget/Id", "codec_validated"),
    }
    with pytest.raises(SystemExit) as failed:
        main(["compile", str(metadata), "--strict", "--out", str(output)])
    assert failed.value.code == 1
    err = capsys.readouterr().err
    assert "Strict enforcement failed (4 gaps)." in err
    assert "Demo.Gadget/Code/@Org.OData.Validation.V1.AllowedValues#Mobile" in err
    assert "qualifier requires application selection" in err
    assert "Demo.Gadget/Id [key_encoding] Canonical encoding requires a Python codec" in err
    assert {file.name: file.read_bytes() for file in output.iterdir()} == before


def test_strict_catalog_reports_missing_reference_and_inferred_navigation_paths(
    tmp_path: Path,
) -> None:
    with pytest.raises(StrictCoverageError) as exc:
        compile_recipe(CATALOG, tmp_path / "recipe", strict=True)
    assert any(
        gap.path == "Other.Comment/Purchase" and gap.status == "loader_required"
        for gap in exc.value.gaps
    )
    (reference,) = [gap for gap in exc.value.gaps if gap.status == "unavailable"]
    assert reference.path == (
        '$metadata/edmx:Reference[@Uri="https://metadata.invalid/core.xml"]'
        '/edmx:Include[@Namespace="Org.OData.Core.V1"]'
    )
    assert reference.reason == "The referenced metadata was unavailable."


def test_strict_reference_path_preserves_the_declared_relative_uri(tmp_path: Path) -> None:
    metadata = tmp_path / "model.edmx"
    metadata.write_text(
        CATALOG.read_text(encoding="utf-8").replace(
            "https://metadata.invalid/core.xml", "vocab/core.xml"
        ),
        encoding="utf-8",
    )
    with pytest.raises(StrictCoverageError) as exc:
        compile_recipe(
            metadata,
            tmp_path / "recipe",
            strict=True,
            metadata_uri="https://example.test/service/$metadata",
        )
    (reference,) = [gap for gap in exc.value.gaps if gap.status == "unavailable"]
    assert reference.path == (
        'https://example.test/service/$metadata/edmx:Reference[@Uri="vocab/core.xml"]'
        '/edmx:Include[@Namespace="Org.OData.Core.V1"]'
    )
    assert "Resolved URI https://example.test/service/vocab/core.xml." in reference.reason
