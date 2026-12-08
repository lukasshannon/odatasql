"""Capture Dataverse Choice metadata through the authenticated read-only client."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator
from itertools import chain
from urllib.parse import parse_qs, urlsplit

from odatasql.edm import Int32, Int64, require_unicode_text
from odatasql.http import join_service_url

from ..client import CaptureClient
from ..json_input import decode_capture_json
from ..manifest import CHOICE_FILE

VERSION_ANNOTATION = "Microsoft.Dynamics.CRM.globalmetadataversion"

# AttributeTypeName.Value distinguishes multi-select choices from other virtual columns.
TYPES = {
    "PicklistType": "Picklist",
    "MultiSelectPicklistType": "MultiSelectPicklist",
    "StateType": "State",
    "StatusType": "Status",
    "BooleanType": "Boolean",
}


def records(value: object, location: str) -> Iterator[dict]:
    """Reject malformed metadata collections before they can become empty lookup tables."""
    if not isinstance(value, list):
        raise ValueError(f"{location}: expected a metadata array")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"{location}[{index}]: expected a metadata object")
        yield item


def attribute_types(attributes: Iterable[dict], logical: str) -> dict[str, str]:
    """Index the attribute names and declared types for one Dataverse table."""
    inventory: dict[str, str] = {}
    for attribute in attributes:
        field = attribute.get("LogicalName")
        if not isinstance(field, str) or not field.strip():
            raise ValueError(f"{logical}: missing attribute logical name")
        type_name = attribute.get("AttributeTypeName")
        declared = type_name.get("Value") if isinstance(type_name, dict) else None
        if not isinstance(declared, str) or not declared.strip():
            raise ValueError(f"{logical}.{field}: missing attribute type name")
        if field in inventory:
            raise ValueError(f"Duplicate Dataverse attribute definition for {logical}.{field}")
        inventory[field] = declared
    return inventory


def verify_collection_count(owner: dict, location: str, member: str, received: int) -> None:
    """Compare a collection's advertised size with the number of entries received."""
    annotations = [key for key in (f"{member}@odata.count", f"{member}@count") if key in owner]
    if not annotations:
        return
    if len(annotations) > 1:
        raise ValueError(f"{location}: duplicate {member} count annotations")
    annotation = annotations[0]
    value = owner[annotation]
    if type(value) is not int and not isinstance(value, str):
        raise ValueError(f"{location}.{annotation}: expected a nonnegative Int64")
    try:
        count = Int64.to_sql(value)
    except ValueError as exc:
        raise ValueError(f"{location}.{annotation}: {exc}") from exc
    if count < 0:
        raise ValueError(f"{location}.{annotation}: expected a nonnegative Int64")
    if count != received:
        raise ValueError(f"{location}.{member}: expected {count}, received {received}")


def continuation(page: dict, property_name: str = "") -> str | None:
    """Read collection continuations in either OData JSON control-information spelling."""
    short = f"{property_name}@nextLink"
    qualified = f"{property_name}@odata.nextLink"
    if short in page and qualified in page:
        raise ValueError(f"Duplicate Dataverse continuation: {short} and {qualified}")
    annotation = short if short in page else qualified
    if annotation not in page:
        return None
    link = page[annotation]
    if not isinstance(link, str) or not link.strip():
        raise ValueError(f"Dataverse metadata: expected a URL in {annotation}")
    return link


def metadata_integer(value: object, location: str) -> int:
    """Read a JSON integer and identify the metadata member when its EDM range is exceeded."""
    if type(value) is not int:
        raise ValueError(f"{location}: expected an Int32")
    try:
        return Int32.to_sql(value)
    except ValueError as exc:
        raise ValueError(f"{location}: {exc}") from exc


def localized_labels(label: object, location: str) -> list[dict]:
    """Merge translations by locale and identify the metadata entry behind any conflict."""
    if label is None:
        return []
    if not isinstance(label, dict):
        raise ValueError(f"{location}: expected a Label object")
    labels: dict[int, str] = {}

    def add(translation: dict, source: str) -> None:
        language = metadata_integer(translation.get("LanguageCode"), f"{source}.LanguageCode")
        text = translation.get("Label")
        if not isinstance(text, str):
            raise ValueError(f"{source}.Label: expected text for language {language}")
        require_unicode_text(text, f"{source}.Label")
        if labels.setdefault(language, text) != text:
            raise ValueError(f"{source}: conflicting labels for language {language}")

    source = f"{location}.Label.LocalizedLabels"
    translations = label.get("LocalizedLabels", [])
    for index, translation in enumerate(records(translations, source)):
        add(translation, f"{source}[{index}]")
    verify_collection_count(label, f"{location}.Label", "LocalizedLabels", len(translations))
    preferred = label.get("UserLocalizedLabel")
    if preferred is not None:
        source = f"{location}.Label.UserLocalizedLabel"
        if not isinstance(preferred, dict):
            raise ValueError(f"{source}: expected a metadata object")
        add(preferred, source)
    return [{"language": language, "label": text} for language, text in sorted(labels.items())]


def choice_definition(attribute: dict, kind: str) -> dict:
    """Collect the field's option set identity, numeric values and translations."""
    global_set = attribute.get("GlobalOptionSet")
    definition = global_set if global_set is not None else attribute.get("OptionSet")
    if not isinstance(definition, dict):
        raise ValueError(f"Missing option set on {attribute['LogicalName']}")
    option_type = definition.get("OptionSetType")
    expected_type = "Picklist" if kind == "MultiSelectPicklist" else kind
    if option_type is not None and option_type != expected_type:
        raise ValueError(
            f"{attribute['LogicalName']}.OptionSetType: expected {expected_type}, got {option_type!r}"
        )
    if global_set is not None and definition.get("IsGlobal") is False:
        raise ValueError(f"{attribute['LogicalName']}.GlobalOptionSet declares IsGlobal=false")
    items = definition.get("Options")
    if kind == "Boolean":
        items = []
        for expected, option_name in enumerate(("FalseOption", "TrueOption")):
            item = definition.get(option_name)
            if (
                not isinstance(item, dict)
                or type(item.get("Value")) is not int
                or item["Value"] != expected
            ):
                raise ValueError(
                    f"{attribute['LogicalName']}.{option_name}: expected integer Value {expected}"
                )
            items.append(item)
    result = {}
    options_path = f"{attribute['LogicalName']}.Options"
    for index, item in enumerate(records(items, options_path)):
        location = f"{options_path}[{index}]"
        value = metadata_integer(item.get("Value"), f"{location}.Value")
        if value in result:
            raise ValueError(f"{location}.Value: duplicate Choice value {value}")
        option = {
            "value": value,
            "labels": localized_labels(
                item.get("Label"), f"{attribute['LogicalName']} option {value}"
            ),
        }
        if kind == "Status" and (state := item.get("State")) is not None:
            option["state"] = metadata_integer(state, f"{location}.State")
        if kind == "State" and (default := item.get("DefaultStatus")) is not None:
            option["default_status"] = metadata_integer(default, f"{location}.DefaultStatus")
        result[value] = option
    if kind != "Boolean":
        verify_collection_count(definition, attribute["LogicalName"], "Options", len(result))
    choice = {
        "kind": kind,
        "options": [result[value] for value in sorted(result)],
    }
    is_global = definition.get("IsGlobal")
    if is_global is not None and not isinstance(is_global, bool):
        raise ValueError(f"{attribute['LogicalName']}.IsGlobal: expected a Boolean")
    if global_set is not None or is_global:
        name = definition.get("Name")
        if name is not None:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"Invalid global option set name on {attribute['LogicalName']}")
            choice["global_option_set"] = name
    return choice


def options(attribute: dict, kind: str) -> list[dict]:
    """Return just the numeric options and their translations."""
    return choice_definition(attribute, kind)["options"]


class DataverseClient(CaptureClient):
    """Enrich a generic capture with Dataverse table and attribute metadata."""

    capture_metadata = {"choice_sha256": "pending"}
    metadata_collections = frozenset({"/EntityDefinitions"})

    def metadata_routes(self, schema: dict) -> tuple[str, ...]:
        """Probe the public relationship and global Choice catalogs in full captures."""
        return (
            "RelationshipDefinitions?$select=MetadataId&$top=1",
            "GlobalOptionSetDefinitions?$select=MetadataId&$top=1",
        )

    def rows(self, path: str) -> Iterator[dict]:
        """Read metadata pages, keeping continuation requests on the same metadata route."""
        route = urlsplit(self.base + path).path
        seen = set()
        while path not in seen:
            seen.add(path)
            response = self.get(
                "dataverse-metadata",
                path,
                headers={
                    "Accept": "application/json",
                    "Prefer": f'odata.include-annotations="{VERSION_ANNOTATION}"',
                },
                save=False,
            )
            if response.status_code != 200:
                raise ValueError(
                    f"Dataverse metadata request returned HTTP {response.status_code}: {path}"
                )
            page = decode_capture_json(response.content, f"Dataverse metadata {route}")
            if not isinstance(page, dict):
                raise ValueError("Expected a Dataverse metadata collection")
            version = page.get("@" + VERSION_ANNOTATION)
            if version is not None:
                if not isinstance(version, str) or not version:
                    raise ValueError("Invalid Dataverse metadata version")
                if self.context.setdefault("choice_metadata_version", version) != version:
                    raise ValueError(
                        "Dataverse metadata changed during Choice capture; retry the capture"
                    )
            yield from records(page.get("value"), "Dataverse metadata collection")
            link = continuation(page)
            if link is None:
                return
            next_url = urlsplit(join_service_url(self.base + path, link))
            root = urlsplit(self.base)
            if (next_url.scheme, next_url.netloc, next_url.path) != (
                root.scheme,
                root.netloc,
                route,
            ) or next_url.fragment:
                raise ValueError("Invalid Dataverse metadata continuation URL")
            path = route[len(root.path) :] + "?" + next_url.query
        raise ValueError("Repeated Dataverse metadata continuation URL")

    def attribute_inventory(self, table: dict, logical: str) -> dict[str, str]:
        """Collect all attribute pages and reconcile any prefix seen before a full reread."""
        path = f"/EntityDefinitions(LogicalName='{logical}')/Attributes"
        link = continuation(table, "Attributes")
        expanded = table.get("Attributes")
        if link is None:
            return attribute_types(records(expanded, f"{logical}.Attributes"), logical)

        expected = urlsplit(self.base + path)
        target = urlsplit(join_service_url(self.base + "/EntityDefinitions", link))
        prefix = records(expanded, f"{logical}.Attributes")
        if (
            isinstance(expanded, list)
            and (target.scheme, target.netloc, target.path)
            == (expected.scheme, expected.netloc, expected.path)
            and not target.fragment
            and "$skiptoken" in parse_qs(target.query)
        ):
            return attribute_types(chain(prefix, self.rows(f"{path}?{target.query}")), logical)

        observed = attribute_types(prefix, logical) if expanded is not None else {}
        inventory = attribute_types(
            self.rows(f"{path}?$select=LogicalName,AttributeTypeName"), logical
        )
        for field, declared in observed.items():
            if inventory.get(field) != declared:
                raise ValueError(
                    f"{logical}.{field}: attribute changed during Dataverse metadata reread"
                )
        return inventory

    def enrich(self, schema: dict) -> None:
        """Discover applicable metadata classes and fetch only their attribute definitions."""
        entity_sets: dict[str, str] = {}
        for item in schema["entity_sets"]:
            name, entity = item["name"], item["entity_type"]
            if entity_sets.setdefault(name, entity) != entity:
                raise ValueError(f"Dataverse entity set name {name!r} maps to multiple EDMX types")
        catalog: dict[str, dict] = {}
        seen_sets: set[str] = set()
        logical_sets: dict[str, str] = {}
        entity_sets_matched: dict[str, str] = {}
        for table in self.rows(
            "/EntityDefinitions?$select=LogicalName,EntitySetName&$expand=Attributes($select=LogicalName,AttributeTypeName)"
        ):
            if "EntitySetName" not in table:
                raise ValueError("Dataverse table definition: missing EntitySetName")
            set_name = table["EntitySetName"]
            if set_name is None:
                continue
            if not isinstance(set_name, str) or not set_name.strip():
                raise ValueError("Invalid Dataverse EntitySetName")
            entity = entity_sets.get(set_name)
            if entity is None:
                continue
            if set_name in seen_sets:
                raise ValueError(f"Duplicate Dataverse table definition for {set_name}")
            seen_sets.add(set_name)
            logical = table.get("LogicalName")
            if not isinstance(logical, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", logical):
                raise ValueError(f"{set_name}: invalid table LogicalName")
            previous = logical_sets.setdefault(logical, set_name)
            if previous != set_name:
                raise ValueError(
                    f"Dataverse LogicalName {logical!r} maps to both {previous!r} and {set_name!r}"
                )
            fields: dict[str, dict] = {}
            inventory = self.attribute_inventory(table, logical)
            verify_collection_count(table, logical, "Attributes", len(inventory))
            for typename in sorted(set(inventory.values()) & TYPES.keys()):
                kind = TYPES[typename]
                expand = "OptionSet" if kind == "Boolean" else "OptionSet,GlobalOptionSet"
                path = f"/EntityDefinitions(LogicalName='{logical}')/Attributes/Microsoft.Dynamics.CRM.{kind}AttributeMetadata?$select=LogicalName&$expand={expand}"
                fetched = set()
                for attribute in self.rows(path):
                    field = attribute.get("LogicalName")
                    if not isinstance(field, str) or not field.strip():
                        raise ValueError(f"{entity}: missing {kind} LogicalName")
                    if field in fields:
                        raise ValueError(f"{entity}: duplicate Dataverse column {field}")
                    fetched.add(field)
                    try:
                        fields[field] = choice_definition(attribute, kind)
                    except ValueError as exc:
                        raise ValueError(f"{entity}: {exc}") from exc
                if {
                    field for field, declared in inventory.items() if declared == typename
                } != fetched:
                    raise ValueError(
                        f"{kind} columns differ from the captured inventory for {entity}"
                    )
            owner = entity_sets_matched.setdefault(entity, set_name)
            if owner != set_name and fields != catalog.get(entity, {}):
                raise ValueError(
                    f"Conflicting Choice definitions for {entity} in {owner!r} and {set_name!r}"
                )
            if fields:
                catalog[entity] = fields
        self.context["choice_inventory"] = {
            "matched_entity_sets": sorted(seen_sets),
            "unmatched_entity_sets": sorted(entity_sets.keys() - seen_sets),
        }
        self.write(CHOICE_FILE, catalog)
        self.context["choice_sha256"] = hashlib.sha256(
            (self.out / CHOICE_FILE).read_bytes()
        ).hexdigest()
        self.checkpoint()
