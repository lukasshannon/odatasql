"""Compile downloaded XML metadata into a verified SQLite schema recipe."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from odatasql.engines.sqlite import SQLiteProfile
from odatasql.http import join_service_url
from odatasql.provenance.detection import sqlite_assessment
from odatasql.provenance.evidence import capture_evidence
from odatasql.sqlite.render.diagram import markdown_diagram
from odatasql.sqlite.render.html_view import schema_html

from .._files import rename_directory
from ..capture.manifest import (
    CHOICE_FILE,
    METADATA_FILE,
    captured_choices,
    captured_references,
    choice_inventory,
    metadata_source,
    read_manifest,
)
from . import MappingReport
from .compiler import compile_model
from .model import Model
from .sources.relationship_index import read_relationship_index


def check_recipe_directory(directory: Path, destination: Path) -> None:
    """Allow replacement only when every entry is a regular recipe output."""
    recipe_files = {"schema.sql", "mapping.json", "schema.md", "schema.html"}
    if any(
        p.name not in recipe_files or not p.is_file() or p.is_symlink() for p in directory.iterdir()
    ):
        raise ValueError(f"Choose a dedicated recipe directory: {destination}")


def publish(out: Path, sql: str, report: MappingReport, *, model: Model | None = None) -> None:
    """Switch to a fully written recipe, restoring the previous one if publication fails."""
    out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    workspace = tempfile.TemporaryDirectory(dir=out.parent, delete=False)
    previous = Path(workspace.name) / "previous"
    published = False
    try:
        staging = Path(workspace.name) / "new"
        staging.mkdir()
        (staging / "schema.sql").write_bytes(sql.encode("utf-8"))
        (staging / "mapping.json").write_bytes(
            (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        )
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(sql)
            if "sqlite_profile" in report.get("provenance", {}):
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Invalid SQLite profile references.")
            (staging / "schema.md").write_bytes(markdown_diagram(db, report).encode("utf-8"))
            (staging / "schema.html").write_bytes(schema_html(db, model, report).encode("utf-8"))
        try:
            if out.exists():
                check_recipe_directory(out, out)
                rename_directory(out, previous)
                # Catch files added after the initial check, before retiring the old tree.
                check_recipe_directory(previous, out)
            rename_directory(staging, out)
            published = True
        except BaseException:
            # Cancellation can arrive just after either directory rename.
            if previous.exists():
                try:
                    if out.exists():
                        raise FileExistsError(out)
                    rename_directory(previous, out)
                except OSError as restore_error:
                    raise OSError(
                        f"Could not restore {out}. Previous recipe retained at {previous}"
                    ) from restore_error
            raise
    finally:
        if published or not previous.exists():
            workspace.cleanup()


@dataclass(frozen=True)
class ModelInputs:
    """One verified snapshot shared by offline detection and compilation."""

    model: Model
    manifest: dict | None
    status: str | None
    hashes: dict[str, str | dict[str, str]]
    uri: str


def read_model(
    metadata: Path, metadata_uri: str | None, references_from_files: Sequence[Sequence[str]]
) -> ModelInputs:
    """Verify offline inputs and resolve exactly the same documents for detection and compilation."""
    directory = metadata.is_dir()
    path = metadata / METADATA_FILE if directory else metadata
    manifest = read_manifest(metadata) if directory else None
    content = path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    captured_uri, status = metadata_source(manifest, digest, len(content))
    if status in ("running", "incomplete"):
        print(
            f"Capture status is {status}. Compiling the verified metadata from that run.",
            file=sys.stderr,
        )
    metadata_uri = metadata_uri or captured_uri or "$metadata"
    captured = (
        captured_references(metadata, manifest)
        if directory and captured_uri == metadata_uri
        else {}
    )
    references = {}
    for uri, filename in references_from_files:
        source = join_service_url(metadata_uri, uri)
        if source in references:
            raise ValueError(f"Duplicate --reference mapping: {source}")
        references[source] = Path(filename).read_bytes()
    model = Model(content, references=references, metadata_uri=metadata_uri, captured=captured)
    inputs: dict[str, str | dict[str, str]] = {"metadata": digest}
    used_references = {
        uri: raw for uri, raw in (captured | references).items() if uri in model.documents
    }
    if used_references:
        inputs["references"] = {
            uri: hashlib.sha256(raw).hexdigest() for uri, raw in sorted(used_references.items())
        }
    return ModelInputs(model, manifest, status, inputs, metadata_uri)


def compile_recipe(
    metadata: Path,
    out: Path,
    *,
    relationships: Path | None = None,
    metadata_uri: str | None = None,
    references_from_files: Sequence[Sequence[str]] = (),
    open_properties: Sequence[tuple[str, str, str]] = (),
    strict: bool = False,
    engine: str | None = None,
    profile: SQLiteProfile | None = None,
) -> MappingReport:
    """Compile a local document or verified capture and publish all four recipe files."""
    directory = metadata.is_dir()
    path = metadata / METADATA_FILE if directory else metadata
    index = relationships or path.with_name("relationships.json")
    out = out.resolve()
    sources = [path, *(Path(filename) for _, filename in references_from_files)]
    if relationships or index.exists():
        sources.append(index)
    if directory:
        sources.extend(metadata / name for name in ("manifest.json", CHOICE_FILE))
    for source_path in sources:
        if source_path.resolve().is_relative_to(out):
            raise ValueError(f"Recipe directory {out} would replace input {source_path}")
    snapshot = read_model(metadata, metadata_uri, references_from_files)
    model, manifest, inputs = snapshot.model, snapshot.manifest, snapshot.hashes.copy()
    companion = None
    if relationships or index.exists():
        raw = index.read_bytes()
        companion = read_relationship_index(index, raw)
        inputs["relationships"] = hashlib.sha256(raw).hexdigest()
    choices, choice_digest = captured_choices(metadata, manifest) if directory else ({}, None)
    if choice_digest:
        inputs["choices"] = choice_digest
    try:
        relations = model.relationships(companion)
    except ValueError as exc:
        if companion is None:
            raise
        raise ValueError(f"While reconciling {index} with the metadata: {exc}") from exc
    sql, report = compile_model(
        model,
        relations,
        open_properties=open_properties,
        choices=choices,
        strict=strict,
        profile=profile,
    )
    # Capture inventories cover only the service's entry EDMX, even when the
    # caller supplies additional referenced documents during offline compilation.
    entry = model.documents.get(snapshot.uri)
    if (
        inventory := choice_inventory(manifest, entry.schemas.values() if entry else model.schemas)
    ) is not None:
        report["choice_inventory"] = inventory
    if snapshot.status in ("running", "incomplete"):
        report["capture_status"] = snapshot.status
    report["provenance"] = sqlite_assessment(
        report["source"], capture=capture_evidence(manifest), engine=engine
    )
    report["input_sha256"] = inputs
    if profile:
        sql = profile.finish(sql, report)
    report["schema_sql_sha256"] = hashlib.sha256(sql.encode("utf-8")).hexdigest()
    publish(out, sql, report, model=model)
    return report
