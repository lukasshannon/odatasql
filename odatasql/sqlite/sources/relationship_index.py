"""Read the relationship index supplied alongside a metadata document."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

from odatasql.capture.json_input import decode_capture_json
from odatasql.edm import require_unicode_text


def _records(owner: dict, key: str, location: str) -> Iterator[tuple[str, dict]]:
    """Yield each object with its location in the companion file."""
    items = owner.get(key)
    if not isinstance(items, list):
        raise ValueError(f"{location}.{key}: expected an array")
    for position, item in enumerate(items):
        path = f"{location}.{key}[{position}]"
        if not isinstance(item, dict):
            raise ValueError(f"{path}: expected an object")
        yield path, item


def _require_strings(record: dict, location: str, *keys: str) -> None:
    """Check the names and multiplicities consumed by the relationship compiler."""
    for key in keys:
        value = record.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{location}.{key}: expected a nonempty string")
        require_unicode_text(value, f"{location}.{key}")


def read_relationship_index(path: Path, raw: bytes) -> dict[str, Any]:
    """Validate the JSON structure before reconciling its relationships with CSDL."""
    index = decode_capture_json(raw, f"{path}: invalid relationship index")
    if not isinstance(index, dict):
        raise ValueError(f"{path}: expected a relationship index object")
    for location, relation in _records(index, "relationships", str(path)):
        _require_strings(relation, location, "id")
        for role in ("principal", "dependent"):
            if role in relation:
                _require_strings(relation, location, role)
        for end_path, end in _records(relation, "ends", location):
            _require_strings(end, end_path, "role", "type", "multiplicity")
        for pair_path, pair in _records(relation, "constraints", location):
            _require_strings(pair, pair_path, "dependent", "principal")
    return index
