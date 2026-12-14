"""Offline and live reconstruction orchestration with independent source and target choices."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from odatasql._files import rename_directory
from odatasql.capture.generic import capture_service
from odatasql.capture.manifest import read_manifest
from odatasql.engines.hana.profile import HanaProfile
from odatasql.engines.mysql.profile import MySQLProfile
from odatasql.engines.native.artifacts import write_json
from odatasql.engines.native.rows import records, stage
from odatasql.engines.oracle.profile import OracleProfile
from odatasql.engines.postgresql.profile import PostgreSQLProfile
from odatasql.engines.sqlite import SQLiteProfile, transfer
from odatasql.engines.sqlserver.profile import SQLServerProfile
from odatasql.http import RequestOptions
from odatasql.populate import populate
from odatasql.population_reporting import PopulationMetrics
from odatasql.provenance.behavior import Experiment, sqlite_replay
from odatasql.provenance.detection import detect, markdown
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
    probe: bool = False,
    probe_errors: bool = False,
    probe_budget: int = 12,
    references: tuple[tuple[str, str], ...] = (),
) -> dict:
    """Publish a new snapshot atomically. Native generation needs no driver or server."""
    if probe_errors and not probe:
        raise ValueError("--probe-errors also requires --probe.")
    if probe_budget < 0:
        raise ValueError("Probe budget must be nonnegative.")
    if probe and (rows or (metadata and metadata.is_file() and not service_url)):
        raise ValueError(
            "Behavioral probes require a capture or --service-url and cannot use local rows."
        )
    if probe and any(
        k.lower() in {"x-http-method", "x-http-method-override", "x-method-override"}
        for k in options.headers
    ):
        raise ValueError("Method override headers are not allowed for behavioral probes.")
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
        experiment = Experiment(report) if probe else None
        legacy = any(
            "schemas.microsoft.com/ado/" in item["edm_namespace"]
            for item in report["source"]["documents"][0]["schemas"]
        )

        def observe(active: Experiment, used: int, traffic: set[str]) -> dict:
            evidence = active.run(
                metadata,
                service_url,
                options,
                delay,
                max(0, max_requests - used),
                probe_budget,
                probe_errors,
                legacy,
            )
            result = detect(
                report["source"],
                capture=signals,
                population=traffic,
                probes=evidence["signals"],
                engine=engine,
                dialect=target,
            )
            result["behavior"] = evidence
            return result

        if target == "sqlite":
            if rows:
                raise ValueError("Local rows require a native SQL dialect.")
            sqlite_profile = SQLiteProfile(
                assessment, report, (local / "schema.sql").read_bytes().decode()
            )
            if with_data:
                populate(
                    metadata,
                    work / "data.sqlite",
                    service_url=service_url,
                    request_options=options,
                    delay=delay,
                    max_requests=max_requests,
                    page_size=page_size,
                    observe_row=experiment.observe if experiment else None,
                    _profile=sqlite_profile,
                    references_from_files=references,
                )
            stats = json.loads((work / "data.sqlite.report.json").read_bytes()) if with_data else {}
            traffic = set(stats.get("signals", []))
            if experiment:
                assessment = observe(experiment, stats.get("request_count", 0), traffic)
                behavior = assessment["behavior"]
                behavior["verification"] = sqlite_replay(behavior)
            elif with_data:
                assessment = detect(
                    report["source"],
                    capture=signals,
                    population=traffic,
                    engine=engine,
                    dialect="sqlite",
                )
            sqlite_profile.configure(assessment, report)
            enriched = compile_recipe(
                metadata,
                local,
                references_from_files=references,
                engine=engine,
                profile=sqlite_profile,
            )
            if report["input_sha256"] != enriched["input_sha256"]:
                raise ValueError("Model changed during reconstruction.")
            report = enriched
            write_json(local / "provenance.json", assessment)
            (local / "provenance.md").write_bytes(markdown(assessment).encode())
            if with_data:
                transfer(
                    work / "data.sqlite",
                    local / "data.sqlite",
                    (local / "schema.sql").read_bytes().decode(),
                    stats["loaded_sets"],
                    sqlite_profile,
                )
                stats["provenance"] = assessment
                stats["snapshot_checks"] = {
                    "values": "passed",
                    "foreign_keys": "passed",
                    "integrity": "passed",
                }
                write_json(local / "data.sqlite.report.json", stats)
            rename_directory(local, out)
            return report
        profile: PostgreSQLProfile | SQLServerProfile | MySQLProfile | OracleProfile | HanaProfile
        if target == "hana":
            profile = HanaProfile(schema)
        elif target == "oracle":
            profile = OracleProfile(schema)
        elif target == "postgresql":
            profile = PostgreSQLProfile(schema)
        elif target in ("mysql", "mariadb"):
            profile = MySQLProfile(target, schema)
        else:
            profile = SQLServerProfile(target, schema)
        plan = profile.plan((local / "schema.sql").read_text("utf8"), report)
        native = work / "native"
        native.mkdir()
        plan["unresolved_relationships"] = []
        plan["with_data"] = with_data or rows is not None
        with closing(sqlite3.connect(work / "sort.sqlite")) as db:
            metrics = PopulationMetrics(options, False)
            if experiment:
                metrics.observe_row = experiment.observe
            if plan["with_data"]:
                snapshot = read_model(metadata, None, references)
                if any(report["input_sha256"][k] != v for k, v in snapshot.hashes.items()):
                    raise ValueError("Model changed during reconstruction.")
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
                    stage(db, snapshot.model, plan, report, stream, legacy, profile.encode)
                plan["unresolved_relationships"] = report.get("unresolved_relationships", [])
            if experiment:
                assessment = observe(experiment, report.get("requests_used", 0), metrics.signals)
            elif plan["with_data"]:
                assessment = detect(
                    report["source"],
                    capture=capture_evidence(snapshot.manifest),
                    population=metrics.signals,
                    engine=engine,
                    dialect=target,
                )
            profile.write(native, db, plan, assessment)
        rename_directory(native, out)
        return plan
