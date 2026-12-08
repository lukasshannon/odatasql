"""Expose OData positions for structural collection properties with a stable order."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.schema.expressions import expression_children, literal_text
from odatasql.sqlite.sources.references import EDM
from odatasql.sqlite.storage.columns import literal, names, q

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


TERMS = {
    "Org.OData.Core.V1.Ordered": "ordered",
    "Org.OData.Core.V1.PositionalInsert": "positional_insert",
}


def tag_value(annotation: Element) -> bool | None:
    """A missing expression uses the vocabulary's true default. None means runtime evaluation."""
    children = expression_children(annotation)
    attributes = {k for k in annotation.attrib if not k.startswith("{")} - {"Term", "Qualifier"}
    if len(attributes) + len(children) > 1:
        raise ValueError(f"{annotation.attrib['Term']}: expected at most one annotation expression")
    if not attributes and not children:
        return True
    if attributes == {"Bool"} and not children:
        value = annotation.attrib["Bool"]
    elif not attributes and len(children) == 1 and children[0].tag == EDM + "Bool":
        value = literal_text(children[0])
    else:
        return None
    value = value.strip(" \t\r\n")
    if value not in ("true", "false"):
        raise ValueError(f"Invalid CSDL Bool expression: {value!r}")
    return value == "true"


type CollectionTags = dict[tuple[str, str | None], bool | None]


def collection_tags(
    model: Model,
) -> tuple[dict[Element, CollectionTags], dict[str, dict[str, CollectionTags]]]:
    """Index ordering annotations on collection-valued members and named entity sets."""
    targets: dict[str, Element] = {}
    tags: dict[Element, CollectionTags] = defaultdict(dict)

    nested: dict[str, dict[str, CollectionTags]] = {}

    def record(
        rules: CollectionTags, target: str, term: str, qualifier: str | None, node: Element
    ) -> None:
        key = (TERMS[term], qualifier)
        if key in rules:
            raise ValueError(f"{target}: duplicate {term} annotation with qualifier {qualifier!r}")
        rules[key] = tag_value(node)

    for owner, declaration in model.elements.items():
        for prop in declaration:
            if prop.tag not in (EDM + "Property", EDM + "NavigationProperty"):
                continue
            if not prop.get("Type", "").startswith("Collection("):
                continue
            targets[owner + "/" + prop.attrib["Name"]] = prop
    for schema in model.schemas:
        for container in schema.findall(EDM + "EntityContainer"):
            owner = schema.attrib["Namespace"] + "." + container.attrib["Name"]
            for resource in container.findall(EDM + "EntitySet"):
                targets[owner + "/" + resource.attrib["Name"]] = resource
    for target, declaration in targets.items():
        for node in declaration.findall(EDM + "Annotation"):
            prefix, _, name = node.attrib["Term"].rpartition(".")
            term = model.aliases.get(prefix, prefix) + "." + name
            if term in TERMS:
                record(tags[declaration], target, term, node.get("Qualifier"), node)
    for declarations in (model.annotations, model.imported_annotations):
        for annotation in declarations:
            if annotation.term not in TERMS:
                continue
            target = annotation.target
            owner, _, path = target.partition("/")
            if target in targets:
                rules = tags[targets[target]]
            elif (
                owner in model.elements
                and "/" in path
                and model.elements[owner].tag in (EDM + "EntityType", EDM + "ComplexType")
            ):
                rules = nested.setdefault(owner, {}).setdefault(path, {})
            else:
                continue
            record(rules, target, annotation.term, annotation.qualifier, annotation.element)
    return tags, nested


def order_mapping(tags: CollectionTags) -> dict:
    """Separate static ordering promises from annotations requiring application context."""
    order: dict = {}
    for (term, qualifier), value in tags.items():
        if qualifier is None and value is not None:
            order[term] = value
        else:
            order.setdefault("application", []).append(
                {"term": term, "qualifier": qualifier, "value": value}
            )
    return order


def map_collection_order(
    table: Table,
    mapping: dict,
    owner: Iterable[str],
    tags: CollectionTags | None,
    identifiers: SqlNames,
    member: str | None = None,
    *,
    root_children: bool | None = None,
) -> None:
    """Add index expressions and a view for an explicitly ordered collection."""
    if not tags:
        return
    order = mapping["order"] = order_mapping(tags)
    if order.get("ordered") is not True:
        return
    owner = tuple(owner)
    partition = list(owner)
    predicate = ""
    view = "@ordered/" + table.name
    if member is not None:
        partition.append("@parent")
        predicate = f" WHERE {q('@member')} = {literal(member)}"
        if member:
            view += "/" + member
    if root_children is not None:
        # Node IDs are unique only within their owner. Match the complete parent key.
        root_match = " AND ".join(f"root.{q(key)} = items.{q(key)}" for key in owner)
        exists = "EXISTS" if root_children else "NOT EXISTS"
        predicate += (
            f" AND {exists} (SELECT 1 FROM {q(table.name)} AS root WHERE {root_match}"
            ' AND root."@node" = items."@parent" AND root."@parent" = 0)'
        )
        if root_children:
            view += "/@root"
    view = identifiers.claim(view)
    # The reverse rank counts from -1 at the last item. One ordered window
    # supplies both ranks, including when deletions leave gaps in the ordinal.
    window = f"PARTITION BY {names(partition)} ORDER BY {q('ordinal')} ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING"
    table.views.append(
        f"CREATE VIEW {q(view)} AS SELECT items.*, row_number() OVER positions - 1 AS {q('@index')}, "
        f"row_number() OVER positions - count(*) OVER positions - 1 AS {q('@index_from_end')} "
        f"FROM {q(table.name)} AS items{predicate} WINDOW positions AS ({window});"
    )
    order.update(
        view=view,
        index_column="@index",
        from_end_column="@index_from_end",
        partition_columns=partition,
    )
