"""Store a media entity's out-of-band default stream against its complete storage identity."""

from __future__ import annotations

from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import LEGACY
from odatasql.sqlite.sources.legacy import boolean_attribute
from odatasql.sqlite.storage.structured import owned_table

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


LEGACY_HAS_STREAM = "{" + LEGACY + "2007/08/dataservices/metadata}HasStream"
CONTROL_COLUMNS = {
    "mediaReadLink": "read_link",
    "mediaEditLink": "edit_link",
    "mediaContentType": "media_content_type",
    "mediaEtag": "etag",
}


def media_owners(model: Model) -> tuple[dict[str, str], list[str]]:
    """Find the first media type in each lineage, using each declaration's CSDL version."""
    owners: dict[str, str | None] = {}
    missing = []
    for entity in model.entities:
        for name in model.lineage(entity):
            if name in owners:
                continue
            declaration = model.entities[name]
            legacy = declaration.tag.startswith("{" + LEGACY)
            flag = declaration.get(LEGACY_HAS_STREAM if legacy else "HasStream")
            if legacy and flag is not None:
                flag = boolean_attribute("HasStream", flag, name)
            if flag not in (None, "false", "true"):
                raise ValueError(f"{name}: invalid HasStream {flag!r}")
            base = declaration.get("BaseType")
            owner = owners[model.resolve(base)] if base else None
            if owner:
                if flag == "false":
                    raise ValueError(
                        f"{name}: HasStream cannot disable the inherited stream from {owner}"
                    )
                if flag is None and model.type_versions[declaration] == "4.01":
                    missing.append(name)
            elif flag == "true":
                if base and not legacy:
                    raise ValueError(
                        f"{name}: HasStream cannot introduce a default stream below a non-media base"
                    )
                owner = name
            owners[name] = owner
    return {name: owner for name, owner in owners.items() if owner}, sorted(missing)


def media_storage(
    model: Model, tables: dict[str, Table], identifiers: SqlNames
) -> tuple[list[Table], dict, list[str]]:
    """Build one stream table per declaring media type and map inherited streams to it."""
    owners, missing = media_owners(model)
    streams = []
    mappings = {}
    for owner in sorted(set(owners.values())):
        parent = tables[owner]
        stream, owner_reference = owned_table(
            parent, parent.column_names, identifiers.claim("@media/" + parent.name)
        )
        stream.props["content"] = Element("Property", Name="content", Type="Edm.Stream")
        for name in ("content_type", *CONTROL_COLUMNS.values()):
            stream.props[name] = Element("Property", Name=name, Type="Edm.String")
        stream.required.update(stream.key)
        stream.column_names = {name: name for name in stream.props}
        streams.append(stream)
        mappings[owner] = {
            "table": stream.name,
            "owner_table": parent.name,
            "owner_columns": {
                parent_col: child_col for child_col, parent_col in owner_reference.items()
            },
            "value_column": "content",
            "content_type_column": "content_type",
            "control_columns": CONTROL_COLUMNS.copy(),
        }
    return streams, {name: mappings[owner] for name, owner in owners.items()}, missing
