"""Capture and populate a service with one credential prompt."""

import argparse
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlsplit

from odatasql.capture.adapters import ADAPTERS
from odatasql.capture.generic import capture_service, service_root
from odatasql.capture.manifest import read_manifest
from odatasql.http import add_request_arguments, read_request_options
from odatasql.populate import add_population_arguments, run_population


def main(argv: Sequence[str] | None = None) -> None:
    """Capture metadata and populate a new SQLite database in one invocation."""
    parser = argparse.ArgumentParser(prog="odatasql fetch", description=main.__doc__)
    parser.add_argument("--service-url", type=service_root, required=True)
    parser.add_argument("--capture-out", type=Path, help="keep the metadata capture here")
    parser.add_argument("--adapter", choices=sorted(ADAPTERS))
    add_request_arguments(parser)
    add_population_arguments(parser)
    parser.set_defaults(delay=2)
    args = parser.parse_args(argv)
    try:
        options = read_request_options(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.max_requests is not None and args.max_requests < 1:
        parser.error("The request limit must be positive.")
    if (
        options.token or any(name.lower() == "authorization" for name in options.headers)
    ) and urlsplit(args.service_url).scheme != "https":
        parser.error("Use an HTTPS service when supplying a bearer token.")
    with tempfile.TemporaryDirectory(prefix="odatasql-fetch-") as work:
        try:
            capture = capture_service(
                args.service_url,
                args.capture_out or Path(work) / "capture",
                mode="check",
                delay=args.delay,
                max_requests=args.max_requests or 2000,
                adapter=args.adapter,
                request_options=options,
            )
            if args.max_requests is not None:
                manifest = read_manifest(capture)
                if manifest is None:
                    raise ValueError("Capture did not write a request manifest.")
                args.max_requests -= len(manifest["requests"])
                if args.max_requests < 1:
                    raise ValueError("Request budget exhausted during capture.")
        except KeyboardInterrupt:
            parser.exit(130, "Capture interrupted.\n")
        except (ValueError, RuntimeError, OSError) as exc:
            parser.exit(1, f"Capture failed: {options.redact(str(exc))}\n")
        run_population(parser, capture, args, options)
