"""Opt-in disposable SQL Server Developer test instance on the local Docker host."""

import importlib
import os
import secrets
import subprocess
import time
from contextlib import closing
from pathlib import Path

from .database import database

IMAGE = "mcr.microsoft.com/mssql/server:2022-latest"


def docker(*args: str, password: str | None = None) -> str:
    """Keep the generated password out of command arguments and diagnostic output."""
    env = os.environ.copy()
    if password:
        env["MSSQL_SA_PASSWORD"] = password
    result = subprocess.run(["docker", *args], capture_output=True, text=True, env=env)
    if result.returncode:
        raise ValueError(f"Docker {args[0]} failed. Check the local Linux engine and image.")
    return result.stdout.strip()


def trial(directory: Path, *, accept_eula: bool) -> dict:
    """Load and verify a trusted recipe, then remove the database and container."""
    if not accept_eula:
        raise ValueError("SQL Server Developer requires explicit --accept-eula for this test.")
    try:
        driver = importlib.import_module("pyodbc")
    except ImportError:
        raise ValueError("Install odatasql[sqlserver] and a SQL Server ODBC driver.") from None
    installed = driver.drivers()
    odbc = next(
        (
            name
            for name in (
                "ODBC Driver 18 for SQL Server",
                "ODBC Driver 17 for SQL Server",
                "SQL Server",
            )
            if name in installed
        ),
        None,
    )
    if not odbc:
        raise ValueError("Install a SQL Server ODBC driver.")
    endpoint = os.getenv("DOCKER_HOST") or docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith(("unix:///", "npipe:////./")) or docker(
        "info", "--format", "{{.OSType}}/{{.Architecture}}"
    ) not in ("linux/x86_64", "linux/amd64"):
        raise ValueError("Use a local x86-64 Linux Docker engine.")
    password = "Ot!7" + secrets.token_hex(24)
    name = "odatasql-" + secrets.token_hex(10)
    docker(
        "run",
        "--rm",
        "-d",
        "--name",
        name,
        "-p",
        "127.0.0.1::1433",
        "-e",
        "ACCEPT_EULA=Y",
        "-e",
        "MSSQL_PID=Developer",
        "-e",
        "MSSQL_SA_PASSWORD",
        IMAGE,
        password=password,
    )
    try:
        port = int(docker("port", name, "1433/tcp").removeprefix("127.0.0.1:"))
        connection = f"DRIVER={{{odbc}}};SERVER=127.0.0.1,{port};UID=sa;PWD={password};"
        if odbc != "SQL Server":
            connection += "Encrypt=yes;TrustServerCertificate=yes;"
        deadline = time.monotonic() + 120
        while True:
            try:
                with closing(
                    driver.connect(connection + "DATABASE=master;", autocommit=True, timeout=3)
                ) as db:
                    db.execute("CREATE DATABASE ODataSQLTest")
                break
            except driver.Error:
                if time.monotonic() >= deadline:
                    raise ValueError("SQL Server did not become ready in two minutes.") from None
                time.sleep(2)
        return database(directory, connection + "DATABASE=ODataSQLTest;", load=True)
    finally:
        docker("rm", "--force", name)
