"""Read JSON metadata from a service response or a saved capture."""

import json
from decimal import Decimal
from typing import Never


def decode_capture_json(raw: bytes, source: str, *, exact_numbers: bool = False) -> object:
    """Require standard JSON numbers and unambiguous object members."""

    def unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
        members = {}
        for name, value in pairs:
            if name in members:
                raise ValueError(f"duplicate JSON member {name!r}")
            members[name] = value
        return members

    def invalid_constant(token: str) -> Never:
        raise ValueError(f"invalid JSON number {token}")

    try:
        return json.loads(
            raw,
            object_pairs_hook=unique_members,
            parse_constant=invalid_constant,
            parse_float=Decimal if exact_numbers else None,
        )
    except RecursionError as exc:
        raise ValueError(f"{source}: JSON nesting exceeds the decoder limit") from exc
    except ValueError as exc:
        raise ValueError(f"{source}: {exc}") from exc
