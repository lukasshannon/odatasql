"""Reject recipes whose coverage contains unresolved enforcement requirements."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from odatasql.sqlite import MappingReport

if TYPE_CHECKING:
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.sources.references import Document

SATISFIED = frozenset({"sqlite_enforced", "mapped", "metadata_only"})


@dataclass(frozen=True)
class EnforcementGap:
    """One declaration and the reason it cannot pass strict compilation."""

    path: str
    feature: str
    status: str
    reason: str


class StrictCoverageError(ValueError):
    """A deterministic list of the enforcement gaps in the compiled model."""

    def __init__(self, gaps: tuple[EnforcementGap, ...]) -> None:
        self.gaps = gaps
        details = "\n".join(f"  {gap.path} [{gap.feature}] {gap.reason}" for gap in gaps)
        super().__init__(f"Strict enforcement failed ({len(gaps)} gaps).\n{details}")


def declaration_path(entry: dict, relationships: dict[str, dict], owners: Collection[str]) -> str:
    """Identify the exact source member, attribute, or qualified annotation."""
    path = entry["target"]
    if entry["kind"] == "facet":
        return f'{path}/@{entry["feature"]}'
    if entry["kind"] == "annotation":
        qualifier = entry.get("qualifier")
        term = entry["feature"] + (f"#{qualifier}" if qualifier is not None else "")
        return f"{path}/@{term}"
    if entry["kind"] == "relationship":
        sources = relationships[path]["navigation_sources"]
        principal_paths = [source for source, role in sources.items() if role == "principal"]
        if entry["feature"] == "required_dependent" and principal_paths:
            path = min(principal_paths)
        elif path not in sources and sources:
            path = min(sources)
        if path in sources:
            declaring = max(
                (owner for owner in owners if path.startswith(owner + ".")), key=len, default=None
            )
            if declaring is not None:
                return f'{declaring}/{path.removeprefix(declaring + ".")}'
    return path


def reference_gaps(
    report: MappingReport, documents: Mapping[str, Document]
) -> list[EnforcementGap]:
    """Identify each missing source selection in the referring metadata document."""
    gaps = []
    for field, tag, selectors in (
        ("unresolved_includes", "Include", {"namespace": "Namespace"}),
        (
            "unresolved_annotation_includes",
            "IncludeAnnotations",
            {
                "term_namespace": "TermNamespace",
                "target_namespace": "TargetNamespace",
                "qualifier": "Qualifier",
            },
        ),
    ):
        for entry in report.get(field, ()):
            attrs = "".join(
                f"[@{attribute}={json.dumps(entry[name], ensure_ascii=False)}]"
                for name, attribute in selectors.items()
                if entry.get(name) is not None
            )
            resolved = entry["uri"]
            declared = documents[entry["document"]].references[resolved].attrib["Uri"]
            uri = json.dumps(declared, ensure_ascii=False)
            path = f'{entry["document"]}/edmx:Reference[@Uri={uri}]/edmx:{tag}{attrs}'
            reason = "The referenced metadata was unavailable."
            if declared != resolved:
                reason += f" Resolved URI {resolved}."
            gaps.append(EnforcementGap(path, tag, "unavailable", reason))
    return gaps


def require_strict_coverage(model: Model, report: MappingReport) -> None:
    """Require SQLite enforcement for the model features tracked by coverage."""
    relationships = {entry["id"]: entry for entry in report["relationships"]}
    gaps = reference_gaps(report, model.documents)
    for entry in report["coverage"]["features"]:
        status = entry["status"]
        if status in SATISFIED or entry["kind"] == "reference":
            continue
        reason = entry["reason"]
        if status == "codec_validated":
            reason = f"Canonical encoding requires a Python codec ({reason})."
        gaps.append(
            EnforcementGap(
                declaration_path(entry, relationships, model.elements.keys()),
                entry["feature"],
                status,
                reason,
            )
        )
    if gaps:
        raise StrictCoverageError(
            tuple(
                sorted(
                    set(gaps),
                    key=lambda gap: (
                        gap.path,
                        gap.feature,
                        gap.status,
                        gap.reason,
                    ),
                )
            )
        )
