"""Select the loader from the generated recipe, never from a connection string."""

import json
from pathlib import Path

from ..postgresql import database as postgres
from ..postgresql.container import trial as postgres_trial
from ..sqlserver import database as sqlserver
from ..sqlserver.container import trial as sqlserver_trial


def dialect(directory: Path) -> str:
    """Reject non-native inputs before contacting a server."""
    value = json.loads((directory / "mapping.json").read_bytes()).get("dialect")
    if value not in ("postgresql", "sqlserver", "azure-sql"):
        raise ValueError("Expected a supported native recipe.")
    return value


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Verify or transactionally load a trusted native snapshot."""
    backend = postgres if dialect(directory) == "postgresql" else sqlserver
    return backend.database(directory, connection, load=load)


def trial(directory: Path, *, accept_eula: bool = False) -> dict:
    """Start a temporary local database of the recipe's target dialect."""
    if dialect(directory) == "postgresql":
        return postgres_trial(directory)
    return sqlserver_trial(directory, accept_eula=accept_eula)
