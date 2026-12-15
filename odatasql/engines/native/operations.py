"""Select the loader from the generated recipe, never from a connection string."""

from pathlib import Path

from ..hana import database as hana
from ..mysql import database as mysql
from ..mysql.container import trial as mysql_trial
from ..oracle import database as oracle
from ..oracle.container import trial as oracle_trial
from ..postgresql import database as postgres
from ..postgresql.container import trial as postgres_trial
from ..sqlserver import database as sqlserver
from ..sqlserver.container import trial as sqlserver_trial
from .artifacts import check_files, read_plan


def dialect(directory: Path, *, check: bool = False) -> str:
    """Reject non-native inputs before contacting a server."""
    plan = read_plan(directory)
    value = plan["dialect"]
    if value not in ("postgresql", "sqlserver", "azure-sql", "mysql", "mariadb", "oracle", "hana"):
        raise ValueError("Expected a supported native recipe.")
    if check:
        check_files(directory, plan)
    return value


def database(directory: Path, connection: str, *, load: bool = False) -> dict:
    """Verify or transactionally load a trusted native snapshot."""
    engine = dialect(directory)
    if engine in ("mysql", "mariadb"):
        return mysql.database(directory, connection, load=load)
    if engine == "oracle":
        return oracle.database(directory, connection, load=load)
    if engine == "hana":
        return hana.database(directory, connection, load=load)
    backend = postgres if engine == "postgresql" else sqlserver
    return backend.database(directory, connection, load=load)


def trial(directory: Path, *, accept_eula: bool = False) -> dict:
    """Start a temporary local database of the recipe's target dialect."""
    engine = dialect(directory, check=True)
    if engine in ("mysql", "mariadb"):
        return mysql_trial(directory, engine)
    if engine == "postgresql":
        return postgres_trial(directory)
    if engine == "oracle":
        return oracle_trial(directory)
    if engine == "hana":
        raise ValueError(
            "Use a licensed HANA instance with --prompt-connection or --connection-stdin."
        )
    return sqlserver_trial(directory, accept_eula=accept_eula)
