"""Offline and live reconstruction orchestration with independent source and target choices."""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from odatasql._files import rename_directory
from odatasql.capture.generic import capture_service
from odatasql.capture.manifest import read_manifest
from odatasql.engines.sqlserver.profile import SQLServerProfile
from odatasql.engines.sqlserver.rows import records, stage
from odatasql.engines.sqlserver.scripts import write_scripts
from odatasql.http import RequestOptions
from odatasql.populate import populate
from odatasql.population_reporting import PopulationMetrics
from odatasql.provenance.detection import detect
from odatasql.provenance.evidence import capture_evidence
from odatasql.sqlite.recipe import compile_recipe, read_model


def reconstruct(
    metadata: Path | None,
    out: Path,
    *,
    engine: str | None = None,
    dialect: str | None = None,
    schema: str = "odata",
    rows: Path | None = None,
    with_data: bool = False,
    service_url: str | None = None,
    options: RequestOptions = RequestOptions(),
    delay: float = 1,
    max_requests: int = 10000,
    page_size: int | None = None,
    references: tuple[tuple[str, str], ...] = (),
) -> dict:
    """Publish a new snapshot atomically. Native generation needs no driver or server."""
    if out.exists() or out.is_symlink():
        raise ValueError("Choose a new output directory.")
    if rows and (with_data or service_url):
        raise ValueError("Choose local rows or online data.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as temporary:
        work = Path(temporary)
        if metadata is None:
            if not service_url:
                raise ValueError("Supply local metadata, a capture, or --service-url.")
            metadata = capture_service(
                service_url,
                work / "capture",
                mode="check",
                delay=delay,
                max_requests=max_requests,
                request_options=options,
            )
            service_url = None
            manifest = read_manifest(metadata)
            if manifest:
                max_requests -= len(manifest["requests"])
        if metadata.is_dir() and service_url:
            raise ValueError("Use the service root already recorded in the capture.")
        if with_data and max_requests < 1:
            raise ValueError("Request budget exhausted before extraction.")
        local = work / "layout"
        report = compile_recipe(metadata, local, references_from_files=references, engine=engine)
        signals = [
            item["rule"]
            for item in report["provenance"]["evidence"]
            if item["location"] == "capture"
        ]
        assessment = detect(report["source"], capture=signals, engine=engine, dialect=dialect)
        target = assessment["target_dialect"]
        if target == "sqlite":
            if rows:
                raise ValueError("Local rows require --dialect sqlserver or azure-sql.")
            if with_data:
                populate(
                    metadata,
                    local / "data.sqlite",
                    service_url=service_url,
                    request_options=options,
                    delay=delay,
                    max_requests=max_requests,
                    page_size=page_size,
                )
            rename_directory(local, out)
            return report
        profile = SQLServerProfile(target, schema)
        plan = profile.plan((local / "schema.sql").read_text("utf8"), report)
        native = work / "native"
        native.mkdir()
        plan["unresolved_relationships"] = []
        plan["with_data"] = with_data or rows is not None
        with closing(sqlite3.connect(work / "sort.sqlite")) as db:
            if plan["with_data"]:
                snapshot = read_model(metadata, None, references)
                if any(report["input_sha256"][k] != v for k, v in snapshot.hashes.items()):
                    raise ValueError("Model changed during reconstruction.")
                legacy = any(
                    "schemas.microsoft.com/ado/" in item["edm_namespace"]
                    for item in report["source"]["documents"][0]["schemas"]
                )
                metrics = PopulationMetrics(options, False)
                stream = records(
                    metadata,
                    report,
                    legacy,
                    rows,
                    service_url,
                    options,
                    delay,
                    max_requests,
                    page_size,
                    metrics,
                )
                with closing(stream):
                    stage(db, snapshot.model, plan, report, stream, legacy)
                plan["unresolved_relationships"] = report.get("unresolved_relationships", [])
                assessment = detect(
                    report["source"],
                    capture=capture_evidence(snapshot.manifest),
                    population=metrics.signals,
                    engine=engine,
                    dialect=target,
                )
            write_scripts(native, db, profile, plan, assessment)
        rename_directory(native, out)
        return plan
