"""Command line bindings for native reconstruction, loading and verification."""

import argparse
import getpass
import sys
from collections.abc import Sequence
from pathlib import Path

from .engines.native.operations import database, trial
from .http import add_request_arguments, read_request_options
from .provenance.rules import ENGINES
from .reconstruct import reconstruct


def show_differences(checks: list[dict]) -> None:
    """Distinguish advisory comparison results from the structural and data checks."""
    differences = [item["id"] for item in checks if item["status"] == "different"]
    if differences:
        print("Behavior differs for " + ", ".join(differences) + ".")


def main(command: str, argv: Sequence[str]) -> None:
    """Read options and secrets, forwarding work to the library."""
    parser = argparse.ArgumentParser(prog=f"odatasql {command}")
    if command == "reconstruct":
        parser.add_argument(
            "metadata", type=Path, nargs="?", help="local EDMX or completed capture"
        )
        parser.add_argument("--out", required=True, type=Path, help="new output directory")
        parser.add_argument("--engine", choices=ENGINES)
        parser.add_argument(
            "--dialect",
            choices=(
                "sqlite",
                "sqlserver",
                "azure-sql",
                "postgresql",
                "mysql",
                "mariadb",
                "oracle",
                "hana",
            ),
        )
        parser.add_argument("--schema", default="odata", help="new native schema")
        parser.add_argument(
            "--reference", nargs=2, action="append", default=[], metavar=("URI", "FILE")
        )
        parser.add_argument("--service-url")
        parser.add_argument("--rows", type=Path, help="directory with one SetName.jsonl per set")
        parser.add_argument("--with-data", action="store_true", help="read rows from the service")
        parser.add_argument("--delay", type=float, default=1)
        parser.add_argument("--max-requests", type=int, default=10000)
        parser.add_argument("--page-size", type=int)
        parser.add_argument("--probe", action="store_true", help="check read-only service behavior")
        parser.add_argument(
            "--probe-errors",
            action="store_true",
            help="also request an unknown field on an authorized service",
        )
        parser.add_argument(
            "--probe-budget",
            type=int,
            default=12,
            help="maximum additional attempts including retries",
        )
        add_request_arguments(parser)
    else:
        parser.add_argument("directory", type=Path, help="trusted native recipe directory")
        auth = parser.add_mutually_exclusive_group(required=True)
        auth.add_argument(
            "--prompt-connection",
            action="store_true",
            help="prompt for a database URI, PostgreSQL DSN or ODBC connection string",
        )
        auth.add_argument(
            "--connection-stdin",
            action="store_true",
            help="read a database URI, PostgreSQL DSN or ODBC connection string from a secure pipe",
        )
        if command == "load":
            auth.add_argument(
                "--test-container",
                action="store_true",
                help="load and verify once in a disposable local database container",
            )
            parser.add_argument(
                "--accept-eula",
                action="store_true",
                help="accept the SQL Server 2022 Developer license for this container run",
            )
    args = parser.parse_args(argv)
    try:
        if command == "reconstruct":
            report = reconstruct(
                args.metadata,
                args.out,
                engine=args.engine,
                probe=args.probe,
                probe_errors=args.probe_errors,
                probe_budget=args.probe_budget,
                dialect=args.dialect,
                schema=args.schema,
                rows=args.rows,
                with_data=args.with_data,
                service_url=args.service_url,
                delay=args.delay,
                max_requests=args.max_requests,
                page_size=args.page_size,
                options=read_request_options(args),
                references=tuple(map(tuple, args.reference)),
            )
            print(f"Generated {report['provenance']['target_dialect']} recipe in {args.out}")
            if evidence := report["provenance"].get("behavior"):
                print(
                    f"Probe requests used {evidence['requests']} of {evidence['budget']}. See provenance.md."
                )
                show_differences(evidence.get("verification", []))
        elif command == "load" and args.test_container:
            result = trial(args.directory, accept_eula=args.accept_eula)
            show_differences(result.get("behavior", []))
            if not result["passed"]:
                parser.exit(1, "Verification failed. See verification.json.\n")
            print("Verification passed. Removed the temporary database instance.")
        else:
            connection = (
                getpass.getpass("Database connection string: ")
                if args.prompt_connection
                else sys.stdin.readline().rstrip("\r\n")
            )
            if not connection:
                raise ValueError("A connection string is required.")
            result = database(args.directory, connection, load=command == "load")
            show_differences(result.get("behavior", []))
            if not result["passed"]:
                parser.exit(1, "Verification failed. See verification.json.\n")
            print("Verification passed. See verification.json.")
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        parser.exit(1, f"{command} failed: {exc}\n")
