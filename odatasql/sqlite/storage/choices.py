"""Render captured column choices as relational lookup values and localized labels."""

from __future__ import annotations

from odatasql.edm import Int32, require_unicode_text

from .columns import literal, q
from .identifiers import SqlNames

CHOICE_KINDS = ("Boolean", "Picklist", "MultiSelectPicklist", "State", "Status")


def _choice_records(value: object, location: str) -> list[dict]:
    """Require an array of metadata objects, including an explicitly empty array."""
    if not isinstance(value, list):
        raise ValueError(f"{location}: expected an array")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"{location}[{index}]: expected an object")
    return value


def _choice_integer(value: object, location: str) -> int:
    """Read a signed 32-bit catalog integer and locate malformed input precisely."""
    if type(value) is not int:
        raise ValueError(f"{location}: expected an integer")
    try:
        return Int32.to_sql(value)
    except ValueError as exc:
        raise ValueError(f"{location}: {exc}") from exc


def choice_storage_type(kind: str) -> str:
    """Return the SQLite type used by a Dataverse selection on the entity row."""
    return "TEXT" if kind == "MultiSelectPicklist" else "INTEGER"


def choice_tables(catalog: dict, names: SqlNames) -> tuple[list[str], dict]:
    """Keep each field's value domain separate, including options without translations."""
    if not catalog:
        return [], {}
    fields = names.claim("@choice/fields")
    values = names.claim("@choice/values")
    labels = names.claim("@choice/labels")
    key = "entity, property, value"
    (value_check,) = Int32.checks("value", {}, ())
    (state_check,) = Int32.checks("state", {}, ())
    (default_check,) = Int32.checks("default_status", {}, ())
    (language_check,) = Int32.checks("language", {}, ())
    field_key = "entity, property"
    field_columns = "entity TEXT NOT NULL, property TEXT NOT NULL"
    columns = f"{field_columns}, value INTEGER NOT NULL CHECK ({value_check})"
    allowed_kinds = ", ".join(literal(kind) for kind in CHOICE_KINDS)
    ddl = [
        f"CREATE TABLE {q(fields)} ({field_columns}, kind TEXT NOT NULL CHECK (kind IN ({allowed_kinds})), "
        f"global_option_set TEXT, PRIMARY KEY ({field_key})) STRICT, WITHOUT ROWID;",
        f"CREATE TABLE {q(values)} ({columns}, state INTEGER CHECK ({state_check} OR state IS NULL), "
        f"default_status INTEGER CHECK ({default_check} OR default_status IS NULL), "
        f"CHECK (state IS NULL OR default_status IS NULL), PRIMARY KEY ({key}), "
        f"FOREIGN KEY ({field_key}) REFERENCES {q(fields)} ({field_key})) STRICT, WITHOUT ROWID;",
        f"CREATE TABLE {q(labels)} ({columns}, language INTEGER NOT NULL CHECK ({language_check}), label TEXT NOT NULL, "
        f"PRIMARY KEY ({key}, language), FOREIGN KEY ({key}) REFERENCES {q(values)} ({key})) STRICT, WITHOUT ROWID;",
    ]
    for entity, properties in sorted(catalog.items()):
        if not isinstance(properties, dict):
            raise ValueError(f"{entity}: expected an object keyed by Choice property")
        for field, choice in sorted(properties.items()):
            location = f"{entity}.{field}"
            if not isinstance(choice, dict):
                raise ValueError(f"{location}: expected a Choice definition")
            kind = choice.get("kind")
            if kind not in CHOICE_KINDS:
                raise ValueError(f"{location}: unknown Choice kind {kind!r}")
            options = _choice_records(choice.get("options"), f"{location}.options")
            owner = f"{literal(entity)}, {literal(field)}"
            name = choice.get("global_option_set")
            if name is not None and (not isinstance(name, str) or not name.strip()):
                raise ValueError(f"{location}.global_option_set: expected a nonempty name")
            global_name = literal(name) if name is not None else "NULL"
            ddl.append(f"INSERT INTO {q(fields)} VALUES ({owner}, {literal(kind)}, {global_name});")
            if kind == "Boolean" and (
                len(options) != 2
                or {option["value"] for option in options if type(option.get("value")) is int}
                != {0, 1}
            ):
                raise ValueError(
                    f"{entity}.{field}: Boolean choices require integer values 0 and 1"
                )
            seen_values: set[int] = set()
            for index, option in enumerate(options):
                option_path = f"{location}.options[{index}]"
                value = _choice_integer(option.get("value"), f"{option_path}.value")
                if value in seen_values:
                    raise ValueError(f"{entity}.{field}: duplicate Choice value {value}")
                seen_values.add(value)
                row = f"{owner}, {value}"
                related_codes = []
                for field_name, required_kind in (("state", "Status"), ("default_status", "State")):
                    related = option.get(field_name)
                    if related is None:
                        related_codes.append("NULL")
                        continue
                    code_path = f"{option_path}.{field_name}"
                    if kind != required_kind:
                        raise ValueError(f"{code_path}: only valid on a {required_kind} option")
                    related_codes.append(str(_choice_integer(related, code_path)))
                ddl.append(f"INSERT INTO {q(values)} VALUES ({row}, {', '.join(related_codes)});")
                seen_languages: set[int] = set()
                label_path = f"{option_path}.labels"
                for number, translation in enumerate(
                    _choice_records(option.get("labels"), label_path)
                ):
                    language, label = translation.get("language"), translation.get("label")
                    if type(language) is not int or not isinstance(label, str):
                        raise ValueError(
                            f"{label_path}[{number}]: expected integer language and text label"
                        )
                    require_unicode_text(label, f"{label_path}[{number}].label")
                    language = _choice_integer(language, f"{label_path}[{number}].language")
                    if language in seen_languages:
                        raise ValueError(
                            f"{entity}.{field}: duplicate language {language} for Choice value {value}"
                        )
                    seen_languages.add(language)
                    text = literal(label)
                    ddl.append(f"INSERT INTO {q(labels)} VALUES ({row}, {language}, {text});")
    return ddl, {
        "fields_table": fields,
        "values_table": values,
        "labels_table": labels,
        "fields": catalog,
    }
