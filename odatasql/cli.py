"""Command-line entry point for OData capture, inspection and SQLite compilation."""

import argparse
import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> None:
    """Show the workflow or dispatch a command to its existing argument parser."""
    parser = argparse.ArgumentParser(
        prog="odatasql",
        description="Capture an OData service and compile its metadata into a SQLite recipe.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Replace the example URL with your OData service root, then run both commands.\n"
            "  odatasql capture --service-url https://example.org/odata/ --mode check --out capture\n"
            "  odatasql compile capture --out recipe\n"
            "Open recipe/schema.html to review the mapping. Use recipe/schema.sql to create the tables.\n\n"
            "For Dataverse Choice labels, add --adapter dataverse to the capture command.\n"
            "For bearer authentication, add --prompt-token.\n\n"
            "To compile a local EDMX file, replace metadata.edmx with its path.\n"
            "  odatasql compile metadata.edmx --out recipe\n\n"
            "Run odatasql COMMAND --help for all options."
        ),
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser(
        "reconstruct",
        help="Generate a PostgreSQL, MySQL, MariaDB, Oracle, SAP HANA, SQL Server, Azure SQL or SQLite snapshot.",
    )
    commands.add_parser("load", help="Load a trusted native snapshot and verify before commit.")
    commands.add_parser("verify", help="Compare a native snapshot with the target database.")
    commands.add_parser(
        "detect", help="Rank source engines from local metadata and captured evidence."
    )
    commands.add_parser("capture", help="Download metadata and survey an OData service.")
    commands.add_parser(
        "inspect", help="List types, entity sets and declarations in local metadata."
    )
    commands.add_parser(
        "compile", help="Generate schema.sql, mapping.json and both schema diagrams."
    )
    commands.add_parser("populate", help="Load supported entity sets into a new SQLite database.")
    commands.add_parser("fetch", help="Capture and populate using one set of credentials.")
    commands.add_parser("diff", help="Compare tables, columns and relationships in two schemas.")
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        parser.print_help()
        return
    command = parser.parse_args(args[:1]).command
    if command in ("reconstruct", "load", "verify"):
        from .native_cli import main as native

        native(command, args[1:])
    elif command == "detect":
        from .provenance.cli import main as detect

        detect(args[1:])
    elif command == "capture":
        from .capture.generic import main as capture

        capture(args[1:], prog="odatasql capture")
    elif command == "inspect":
        from .inspect import main as inspect

        inspect(args[1:], prog="odatasql inspect")
    elif command == "populate":
        from .populate import main as populate

        populate(args[1:])
    elif command == "fetch":
        from .fetch import main as fetch

        fetch(args[1:])
    elif command == "diff":
        from .diff import main as diff

        diff(args[1:])
    elif command == "compile":
        from .sqlite.__main__ import main as compile_command

        compile_command(args[1:], prog="odatasql compile")
