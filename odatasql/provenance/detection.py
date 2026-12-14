"""Rank database and framework candidates without coupling them to SQLite DDL."""

from __future__ import annotations

from collections.abc import Iterable
from html import escape

from .evidence import known_signals, metadata_evidence
from .rules import ENGINES, RULES

FALLBACK = "sqlite"


def rank(facts: list[dict], *, frameworks: bool) -> list[dict]:
    """Score a family only once, retaining repeated occurrences for traceability."""
    candidates: dict[str, dict] = {}
    for fact in facts:
        rule = RULES.get(fact["rule"])
        if rule is None or rule.framework != frameworks:
            continue
        name = rule.candidate
        item = candidates.setdefault(
            name, {"name": name, "support": [], "contradictions": [], "weights": {}}
        )
        item["support"].append(fact["id"])
        weights = item["weights"]
        weights[rule.family] = max(rule.weight, weights.get(rule.family, 0))
    if not frameworks:
        for item in candidates.values():
            for fact in facts:
                rule = RULES.get(fact["rule"])
                if not rule or rule.framework or rule.candidate == item["name"]:
                    continue
                if {item["name"], rule.candidate} == {"sqlserver", "azure-sql"}:
                    continue
                if rule.family == "product":
                    item["contradictions"].append(fact["id"])
                    item["weights"]["incompatible_product"] = -100
                elif rule.family in {"driver", "store"} and "product" in item["weights"]:
                    item["contradictions"].append(fact["id"])
                elif rule.family == "driver" and "driver" in item["weights"]:
                    item["contradictions"].append(fact["id"])
                    item["weights"]["conflicting_driver"] = -50
    for item in candidates.values():
        item["score"] = sum(item["weights"].values())
    return sorted(candidates.values(), key=lambda item: (-item["score"], item["name"]))


def selection(candidates: list[dict], fallback: str | None) -> dict:
    """Keep ambiguity explicit. A weak naming clue alone cannot select a database."""
    if not candidates:
        return {
            "name": fallback,
            "status": "defaulted" if fallback else "unknown",
            "confidence": "none",
            "reason": "No identifying evidence",
        }
    best = candidates[0]
    lead = best["score"] - max(0, candidates[1]["score"] if len(candidates) > 1 else 0)
    direct = [
        item
        for item in candidates
        if "product" in item["weights"] and item["weights"]["product"] == 100
    ]
    if {item["name"] for item in direct} == {"azure-sql", "sqlserver"}:
        # Azure SQL is a more specific deployment of the same dialect family.
        direct = [item for item in direct if item["name"] == "azure-sql"]
    if len(direct) == 1:
        best = direct[0]
        conflict = bool(best["contradictions"])
        return {
            "name": best["name"],
            "status": "observed",
            "confidence": "moderate" if conflict else "high",
            "reason": (
                "Explicit product declaration with conflicting signals"
                if conflict
                else "Explicit product declaration"
            ),
        }
    if len(direct) > 1 or lead < 5 or best["score"] < 10:
        return {
            "name": fallback,
            "status": "defaulted" if fallback else "unknown",
            "confidence": "none",
            "reason": (
                "Conflicting product declarations"
                if len(direct) > 1
                else "Insufficient separation or support"
            ),
        }
    high = best["score"] >= 75 and lead >= 30
    moderate = best["score"] >= 40 and lead >= 15
    confidence = "high" if high else "moderate" if moderate else "low"
    return {
        "name": best["name"],
        "status": "inferred",
        "confidence": confidence,
        "reason": "Highest independent evidence score",
    }


def detect(
    source: dict,
    *,
    capture: Iterable[str] = (),
    population: Iterable[str] = (),
    probes: Iterable[str] = (),
    engine: str | None = None,
    dialect: str | None = None,
) -> dict:
    """Produce a deterministic, value-free assessment and apply independent overrides."""
    for value in (engine, dialect):
        if value is not None and value not in ENGINES:
            raise ValueError("Unsupported engine or dialect")
    signals = set(metadata_evidence(source))
    for channel, observations in (
        ("capture", capture),
        ("population", population),
        ("probe", probes),
    ):
        signals.update((signal, channel) for signal in known_signals(list(observations)))
    facts = []
    for code, where in sorted(signals):
        rule = RULES.get(code)
        fact: dict = {
            "id": f"{where}/{code}",
            "rule": code,
            "location": where,
            "status": "observed",
        }
        if rule:
            fact.update(
                candidate=rule.candidate,
                kind="framework" if rule.framework else "engine",
                weight=rule.weight,
                family=rule.family,
                reason=rule.reason,
            )
        else:
            fact.update(kind="transport", weight=0, reason="Host, protocol or wire format only")
        facts.append(fact)
    engines = rank(facts, frameworks=False)
    frameworks = rank(facts, frameworks=True)
    original = selection(engines, FALLBACK)
    selected = engine or original["name"]
    return {
        "version": "1.0",
        "rules_version": "1.0",
        "evidence": facts,
        "framework": selection(frameworks, None),
        "framework_candidates": frameworks,
        "detected_engine": original,
        "engine_candidates": engines,
        "source_engine": {"name": selected, "status": "overridden"} if engine else dict(original),
        "target_dialect": dialect or selected,
        "target_policy": "explicit" if dialect else "follow-source",
        "overrides": {"engine": engine, "dialect": dialect},
    }


def sqlite_assessment(
    source: dict,
    *,
    capture: Iterable[str] = (),
    population: Iterable[str] = (),
    engine: str | None = None,
) -> dict:
    """Report the fixed target separately from explicit overrides in the planning CLI."""
    result = detect(source, capture=capture, population=population, engine=engine)
    result["target_policy"] = "sqlite-workflow"
    result["target_dialect"] = "sqlite"
    return result


def markdown(report: dict) -> str:
    """Render only normalized technical evidence, never service-controlled strings."""
    detected = report["detected_engine"]
    source = report["source_engine"]
    framework = report["framework"]
    finding = (
        "Source unknown. SQLite is the fallback."
        if detected["status"] == "defaulted"
        else f"Source **{detected['name']}** ({detected['status']}, confidence {detected['confidence']})."
    )
    lines = [
        "## Engine provenance",
        "",
        f"{finding} {detected['reason']}.",
        f"Selected source **{source['name']}** ({source['status']}). Target **{report['target_dialect']}**.",
        (
            f"Framework **{framework['name']}** ({framework['status']})."
            if framework["name"]
            else "Framework unknown."
        ),
        "",
        "Scores rank evidence. Higher scores indicate stronger support.",
        "",
    ]
    for label, key in (("Engine", "engine_candidates"), ("Framework", "framework_candidates")):
        for item in report[key]:
            lines.append(
                f"- {label} {item['name']} scored {item['score']} "
                f"({', '.join(f'{name} {weight:+d}' for name,weight in item['weights'].items())}). "
                f"Supported by {', '.join(item['support'])}."
            )
            if item["contradictions"]:
                lines.append("  Conflicts with " + ", ".join(item["contradictions"]) + ".")
    if report["evidence"]:
        lines.extend(["", "### Observations", ""])
        for fact in report["evidence"]:
            lines.append(f"- {fact['id']} (+{fact['weight']}) · {fact['reason']}")
    if behavior := report.get("behavior"):
        lines.extend(
            [
                "",
                "### Behavioral probes",
                "",
                behavior["scope"],
                f"Attempts {behavior['requests']} of {behavior['budget']}.",
            ]
        )
        for probe in behavior["probes"]:
            detail = probe.get("reason", probe.get("result", ""))
            lines.append(
                f"    {probe['set']} · {probe['id']} · {probe['description']} · {probe['outcome']} {detail} · attempts {probe['requests']}"
            )
        for name, sample in behavior["samples"].items():
            lines.append(f"    {name} · {sample}")
        for check in behavior.get("verification", []):
            lines.append(f"    SQLite · {check['id']} · {check['status']}")
    if profile := report.get("sqlite_profile"):
        lines.extend(["", "### SQLite storage", "", *profile["limitations"], ""])
        for table, fields in profile["columns"].items():
            for column, spec in fields.items():
                source = spec["source_store"]
                types = ", ".join(source["types"]) or "unknown"
                lines.append(
                    f"    {table}.{column} · {types} ({source['status']}) → {spec['declared_type']} · {spec['affinity']} affinity · {spec['representation']} · {spec['collation'] or 'no text comparison'}"
                )
                if "fallback" in spec:
                    lines.append("        " + spec["fallback"])
    return "\n".join(lines) + "\n"


def html(report: dict) -> str:
    """Show the decision up front and keep the ranked observations expandable."""
    source = report["source_engine"]
    title = (
        f"Engine provenance · {source['name']} ({source['status']}) → {report['target_dialect']}"
    )
    details = markdown(report).split("\n", 2)[2].replace("**", "").replace("### ", "")
    return (
        f"<details><summary>{escape(title)}</summary>"
        '<pre style="white-space:pre-wrap;overflow-wrap:anywhere">'
        + escape(details)
        + "</pre></details>"
    )
