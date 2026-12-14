"""Compile downloaded XML metadata into a verified SQLite schema recipe."""

import argparse
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from pathlib import Path

from odatasql.provenance.rules import ENGINES

from .recipe import compile_recipe
from .recipe import publish as publish


def main(argv: Sequence[str] | None = None, *, prog: str | None = None) -> None:
    """Compile one metadata document or capture directory and publish its verified recipe."""
    parser = argparse.ArgumentParser(prog=prog, description=__doc__)
    parser.add_argument("metadata", type=Path, help="EDMX/XML file or crawler output directory")
    parser.add_argument(
        "--relationships", type=Path, help="optional relationship index (auto-detected beside XML)"
    )
    parser.add_argument(
        "--reference",
        nargs=2,
        action="append",
        default=[],
        metavar=("URI", "FILE"),
        help="map a referenced schema document URI to a local XML file (repeatable)",
    )
    parser.add_argument(
        "--metadata-uri", help="entry document URI for resolving relative references"
    )
    parser.add_argument(
        "--open-property",
        nargs=3,
        action="append",
        default=[],
        metavar=("OWNER", "NAME", "TYPE"),
        help="project a property of an open entity or complex type using its EDM type (repeatable)",
    )
    parser.add_argument("--out", type=Path, default=Path("build/sqlite"))
    parser.add_argument(
        "--strict", action="store_true", help="require SQLite enforcement for covered features"
    )
    parser.add_argument(
        "--engine", choices=ENGINES, help="override the reported source engine only"
    )
    parser.add_argument(
        "--dialect",
        choices=["sqlite"],
        default="sqlite",
        help="SQLite is the supported compilation target",
    )
    args = parser.parse_args(argv)
    try:
        report = compile_recipe(
            args.metadata,
            args.out,
            relationships=args.relationships,
            metadata_uri=args.metadata_uri,
            references_from_files=args.reference,
            open_properties=args.open_property,
            strict=args.strict,
            engine=args.engine,
        )
    except (OSError, KeyError, ValueError, ET.ParseError, sqlite3.Error) as exc:
        parser.exit(1, f"Compilation failed: {exc}\n")
    summary = report["summary"]
    relationships = summary["declared_relationships"] + len(summary["inferred_relationships"])
    print(
        f"SQLite tables: {summary['sqlite_tables']} ({summary['entity_tables']} for entity types)"
        f"\nSQLite foreign keys: {summary['sqlite_foreign_keys']}"
        f"\nOData relationships: {relationships}\nRecipe: {args.out}"
    )


if __name__ == "__main__":
    main()
