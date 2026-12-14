"""Read-only CLI for offline engine detection and target planning."""

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from xml.etree.ElementTree import ParseError

from odatasql.sqlite.recipe import read_model

from .detection import detect, markdown
from .evidence import capture_evidence
from .rules import ENGINES
from .source import source_report


def main(argv: Sequence[str] | None = None) -> None:
    """Report source evidence without creating a database or issuing any requests."""
    parser = argparse.ArgumentParser(prog="odatasql detect", description=__doc__)
    parser.add_argument("metadata", type=Path, help="capture directory or local EDMX")
    parser.add_argument("--metadata-uri", help="entry URI for resolving relative references")
    parser.add_argument(
        "--reference", nargs=2, action="append", default=[], metavar=("URI", "FILE")
    )
    parser.add_argument("--engine", choices=ENGINES, help="override the inferred source database")
    parser.add_argument(
        "--dialect", choices=ENGINES, help="planned target only, defaults to selected source"
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    try:
        snapshot = read_model(args.metadata, args.metadata_uri, args.reference)
        result = detect(
            source_report(snapshot.model.source_inputs),
            capture=capture_evidence(snapshot.manifest),
            engine=args.engine,
            dialect=args.dialect,
        )
    except (ValueError, KeyError, OSError, ParseError) as exc:
        parser.exit(1, f"Detection failed: {exc}\n")
    if args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        print(markdown(result), end="")
