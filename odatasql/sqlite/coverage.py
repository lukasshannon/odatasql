"""Describe the compiler's verified mappings and the rules still left to callers."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import edm_child, edm_children, expand_alias
from odatasql.sqlite import MappingReport
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.property_mapping import StorageTarget

CORE = "Org.OData.Core.V1."
ALLOWED_VALUES = "Org.OData.Validation.V1.AllowedValues"


@dataclass(frozen=True)
class ColumnEvidence:
    """Storage rules recorded when a physical column is emitted."""

    required: bool
    conditional_required: bool
    default: bool
    conditional_default: bool
    checks: bool
    key_codec: str | None


def storage_targets(targets: Sequence[StorageTarget]) -> list[dict]:
    """Express the physical references in the same shape as property_targets."""
    return [
        {"object": table, "column": column}
        for table, column in sorted(set(targets), key=lambda item: (item[0], item[1] or ""))
    ]


def facet_status(
    name: str, value: str, edm_type: str, evidence: Sequence[ColumnEvidence]
) -> tuple[str, str]:
    """Classify only facets for which the generated representation supplies evidence."""
    if not evidence:
        return "unclassified", "No classified scalar storage rule for this facet."
    if name == "Collation":
        return (
            "application_required",
            "Use the declared service comparison for equality and ordering.",
        )
    if name == "Nullable" and value in ("false", "0"):
        if all(field.required or field.conditional_required for field in evidence):
            return "sqlite_enforced", "SQLite rejects null for each applicable stored value."
    if name == "Nullable" and value in ("true", "1"):
        if all(not field.required and not field.conditional_required for field in evidence):
            return "sqlite_enforced", "The stored columns permit null where other rules allow it."
    if name == "DefaultValue":
        if all(field.default for field in evidence):
            return "sqlite_enforced", "The stored columns declare a SQL default."
        if all(field.default or field.conditional_default for field in evidence):
            return "loader_required", "Apply member defaults when the enclosing value is present."
    if name == "MaxLength" and edm_type in ("Edm.String", "Edm.Binary"):
        digits = value.lstrip("0")
        if value.isascii() and value.isdigit() and len(digits) < 19:
            if all(field.checks for field in evidence):
                return "sqlite_enforced", "SQLite checks character or byte length."
    if name == "Unicode" and edm_type == "Edm.String" and value in ("false", "0"):
        if all(field.checks for field in evidence):
            return "sqlite_enforced", "SQLite checks the ASCII domain."
    if name in ("Precision", "Scale") and edm_type == "Edm.Decimal":
        if value.isascii() and value.isdigit() and len(value.lstrip("0")) < 19:
            if all(field.checks for field in evidence):
                return "sqlite_enforced", "SQLite checks the decimal precision or scale."
    return "unclassified", "Coverage for this facet has no classified enforcement rule."


def annotations_at(node: Element, target: str) -> Iterator[tuple[str, Element]]:
    """Find inline annotations and give nested declarations readable source paths."""
    children = edm_children(node)
    kinds: Counter[str] = Counter()
    for child in children:
        kind = child.tag.rpartition("}")[2]
        kinds[kind] += 1
        if kind == "Annotation":
            yield target, child
        elif kind != "Annotations":
            name = child.get("Name") or f"{kind}[{kinds[kind]}]"
            yield from annotations_at(child, f"{target}/{name}")


def annotation_features(model: Model, report: MappingReport) -> Iterator[dict]:
    """Join source annotations to the compiler's explicit enforcement decisions."""
    annotations = [
        (target, expand_alias(node.attrib["Term"], model.aliases), node.get("Qualifier"), node)
        for schema in model.schemas
        for target, node in annotations_at(schema, schema.attrib["Namespace"])
        if "Term" in node.attrib
    ]

    # Inline schema children use a dot between namespace and top-level declaration.
    def normalized(target: str) -> str:
        namespace, sep, path = target.partition("/")
        return namespace + ("." + path if sep else "")

    annotations = [
        (normalized(target), term, qualifier, node) for target, term, qualifier, node in annotations
    ]
    annotations.extend(
        (item.target, item.term, item.qualifier, item.element)
        for item in (*model.annotations, *model.imported_annotations)
    )
    applied: dict[str, list[StorageTarget]] = defaultdict(list)
    for entry in report.get("allowed_values", ()):
        applied[entry["target"]].append((entry["table"], entry["column"]))
    application = {
        (entry["target"], entry.get("qualifier")): entry["reason"]
        for entry in report.get("application_allowed_values", ())
    }
    alternate: dict[tuple[str, str | None], list[dict]] = defaultdict(list)
    for entry in report.get("alternate_keys", ()):
        alternate[entry["target"], entry.get("qualifier")].append(entry)

    for target, term, qualifier, node in annotations:
        status, reason = "unclassified", "No enforcement decision is recorded for this annotation."
        targets: list[StorageTarget] = []
        if term == ALLOWED_VALUES:
            if (target, qualifier) in application:
                status, reason = "application_required", application[target, qualifier]
            elif qualifier is None and target in applied:
                status, reason = "sqlite_enforced", "SQLite enforces the declared allowed values."
                targets = applied[target]
            elif target in report.get("unmapped_allowed_values", ()):
                status, reason = "unmapped", "The allowed values have no stored occurrence."
        elif term == CORE + "AlternateKeys":
            decisions = alternate.get((target, qualifier), [])
            if decisions and all(entry["status"] == "sqlite" for entry in decisions):
                status, reason = "sqlite_enforced", "SQLite enforces the alternate-key uniqueness."
                targets = [
                    (entry["table"], column)
                    for entry in decisions
                    if "table" in entry
                    for column in entry["columns"]
                ]
            elif decisions:
                status, reason = (
                    "application_required",
                    "At least one declared key requires application evaluation.",
                )
        elif term in (CORE + "Description", CORE + "LongDescription"):
            status, reason = "metadata_only", "Descriptive metadata."
        elif term == CORE + "Ordered" and node.get("Bool") == "true" and qualifier is None:
            status, reason = "loader_required", "Retain the order observed in the OData response."
        yield {
            "kind": "annotation",
            "target": target,
            "feature": term,
            "qualifier": qualifier,
            "status": status,
            "reason": reason,
            "targets": storage_targets(targets),
        }


def feature_coverage(
    model: Model,
    report: MappingReport,
    declarations: Mapping[str, list[StorageTarget]],
    columns: Mapping[StorageTarget, ColumnEvidence],
    navigation_bindings: Iterable[dict] = (),
) -> dict:
    """Build an additive coverage inventory from the parsed model and emitted storage rules."""
    features: list[dict] = []
    collections = {item["collection_table"]: item for item in report.get("collections", ())}
    required_references = {
        path
        for relation in report["relationships"]
        if relation.get("sql_columns") and relation["multiplicities"][0] == "1"
        for path, role in relation["navigation_sources"].items()
        if role == "dependent"
    }
    for owner, element in model.elements.items():
        if entity := report["entities"].get(owner):
            table = entity["table"]
            if edm_child(element, "Key") is not None:
                keys = [
                    entity["properties"][key]["column"]
                    for key in entity["key"]
                    if key in entity["properties"]
                ]
                if scope := entity.get("set_column"):
                    keys.insert(0, scope)
                features.append(
                    {
                        "kind": "entity",
                        "target": owner,
                        "feature": "key",
                        "status": "sqlite_enforced",
                        "reason": "SQLite checks the primary key of each stored row.",
                        "targets": storage_targets([(table, name) for name in keys]),
                    }
                )
            if element.get("OpenType") in ("true", "1"):
                features.append(
                    {
                        "kind": "facet",
                        "target": owner,
                        "feature": "OpenType",
                        "value": element.attrib["OpenType"],
                        "status": "application_required",
                        "reason": "Select explicit storage projections for dynamic properties.",
                        "targets": storage_targets([(table, None)]),
                    }
                )
        for node in edm_children(element):
            kind = node.tag.rpartition("}")[2]
            if kind not in ("Property", "NavigationProperty"):
                continue
            target = f'{owner}/{node.attrib["Name"]}'
            physical = list(dict.fromkeys(declarations.get(target, ())))
            shared = {"target": target, "targets": storage_targets(physical)}
            features.append(
                {
                    **shared,
                    "kind": "property" if kind == "Property" else "navigation",
                    "feature": "storage",
                    "value": node.get("Type", node.get("Relationship")),
                    "status": "mapped" if physical else "unmapped",
                    "reason": (
                        "Mapped to the listed SQLite objects."
                        if physical
                        else "No SQLite storage target was emitted."
                    ),
                }
            )
            declared = node.get("Type", "")
            item_type = declared.removeprefix("Collection(").removesuffix(")")
            edm_type = expand_alias(item_type, model.aliases)
            scalar_targets = physical
            if declared.startswith("Collection("):
                scalar_targets = [
                    (table, collections[table]["columns"].get("value"))
                    for table, column in physical
                    if column is None and table in collections
                ]
            evidence = [columns[item] for item in scalar_targets if item in columns]
            if (
                kind != "Property"
                or model.elements.get(edm_type) is not None
                and edm_type not in model.type_definitions
                and edm_type not in model.enums
            ):
                evidence = []
            for facet, value in sorted(node.attrib.items()):
                if facet in {"Name", "Type", "Relationship"}:
                    continue
                if facet == "Nullable" and declared.startswith("Collection("):
                    status, reason = (
                        "unclassified",
                        "Collection and item nullability depend on the metadata version.",
                    )
                elif (
                    kind == "NavigationProperty"
                    and facet == "Nullable"
                    and value in ("false", "0")
                    and f'{owner}.{node.attrib["Name"]}' in required_references
                ):
                    status, reason = (
                        "sqlite_enforced",
                        "SQLite requires the target key where the navigation applies.",
                    )
                else:
                    effective = (
                        model.type_definitions[edm_type].underlying_type.edm_name
                        if edm_type in model.type_definitions
                        else edm_type
                    )
                    status, reason = facet_status(facet, value, effective, evidence)
                features.append(
                    {
                        **shared,
                        "kind": "facet",
                        "feature": facet,
                        "value": value,
                        "status": status,
                        "reason": reason,
                    }
                )
            codecs = sorted({field.key_codec for field in evidence if field.key_codec})
            if codecs:
                features.append(
                    {
                        **shared,
                        "kind": "property",
                        "feature": "key_encoding",
                        "status": "codec_validated",
                        "reason": ", ".join(codecs),
                    }
                )

    for name, definition in report.get("type_definitions", {}).items():
        physical = [(item["table"], item["column"]) for item in definition["columns"]]
        evidence = [columns[item] for item in physical if item in columns]
        for facet, value in sorted(definition["facets"].items()):
            status, reason = facet_status(facet, value, definition["underlying_type"], evidence)
            features.append(
                {
                    "kind": "facet",
                    "target": name,
                    "feature": facet,
                    "value": value,
                    "status": status,
                    "reason": reason,
                    "targets": storage_targets(physical),
                }
            )

    for relation in report["relationships"]:
        dependent = report["entities"].get(relation["dependent"], {}).get("table")
        if "link_table" in relation:
            physical = [(relation["link_table"], None)]
        else:
            physical = (
                [(dependent, child) for child, _ in relation.get("sql_columns", ())]
                if dependent
                else []
            )
        shared = {
            "kind": "relationship",
            "target": relation["id"],
            "origin": relation["mapping"],
            "targets": storage_targets(physical),
        }
        features.append(
            {
                **shared,
                "feature": "referential_integrity",
                "status": "sqlite_enforced",
                "reason": "The generated foreign keys verify related rows.",
            }
        )
        if relation["mapping"] == "inferred" or relation.get("inferred_key_columns"):
            features.append(
                {
                    **shared,
                    "feature": "relationship_values",
                    "status": "loader_required",
                    "reason": "Supply values for the inferred relationship when loading rows.",
                }
            )
        if relation.get("multiplicities", [None, None])[1] == "1":
            if relation.get("inverse_sql_columns") or relation.get("self_partner"):
                status, reason = "sqlite_enforced", "SQLite checks the required inverse reference."
            elif relation.get("subtype_cardinality"):
                status, reason = (
                    "unclassified",
                    "Subtype-specific cardinality is reported separately.",
                )
            else:
                status, reason = (
                    "application_required",
                    "Verify that each principal has its required dependent.",
                )
            features.append(
                {**shared, "feature": "required_dependent", "status": status, "reason": reason}
            )

    for key in ("unresolved_includes", "unresolved_annotation_includes"):
        for item in report.get(key, ()):
            features.append(
                {
                    "kind": "reference",
                    "target": item["uri"],
                    "feature": item.get("namespace", item.get("term_namespace")),
                    "status": "unavailable",
                    "reason": "The referenced metadata was unavailable.",
                    "targets": [],
                }
            )
    features.extend(annotation_features(model, report))
    features.extend(navigation_bindings)
    features.sort(
        key=lambda entry: (
            entry["target"],
            entry["kind"],
            entry["feature"],
            entry.get("qualifier") or "",
        )
    )
    return {
        "version": 1,
        "counts": dict(sorted(Counter(item["status"] for item in features).items())),
        "features": features,
    }
