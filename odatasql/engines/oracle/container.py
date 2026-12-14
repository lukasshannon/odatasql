"""Disposable loopback-only database for Oracle integration checks."""

import json
import os
import secrets
import time
from pathlib import Path

from ..native.docker import docker
from .database import database, driver, settings
from .profile import OracleProfile


def trial(directory: Path) -> dict:
    """Test a generated snapshot in an isolated server and remove the instance afterward."""
    client = driver()
    endpoint = os.getenv("DOCKER_HOST") or docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if (
        not endpoint.startswith(("unix:///", "npipe:////./"))
        or docker("info", "--format", "{{.OSType}}") != "linux"
    ):
        raise ValueError("A local Linux Docker engine is required.")
    owner = OracleProfile(json.loads((directory / "mapping.json").read_bytes())["schema"]).schema
    name = "odatasql-oracle-" + secrets.token_hex(10)
    password = "Ot7" + secrets.token_hex(11)
    docker(
        "run",
        "--rm",
        "-d",
        "--name",
        name,
        "-p",
        "127.0.0.1::1521",
        "-e",
        "ORACLE_PWD",
        "container-registry.oracle.com/database/free:latest-lite",
        password=password,
        variable="ORACLE_PWD",
    )
    try:
        port = int(docker("port", name, "1521/tcp").removeprefix("127.0.0.1:"))
        deadline = time.monotonic() + 240
        while docker(
            "inspect", "--format", "{{.State.Health.Status}}", name
        ) != "healthy" or "DATABASE IS READY TO USE" not in docker("logs", name):
            if time.monotonic() >= deadline:
                raise ValueError("Temporary Oracle database did not become ready.")
            time.sleep(2)
        endpoint = f":{password}@127.0.0.1:{port}/FREEPDB1"
        try:
            with client.connect(**settings("oracle://system" + endpoint)) as db, db.cursor() as cur:
                cur.execute(
                    f'CREATE USER "{owner}" IDENTIFIED BY "{password}" QUOTA 100M ON SYSTEM'
                )
                cur.execute(f'GRANT CREATE SESSION, CREATE TABLE, CREATE SEQUENCE TO "{owner}"')
        except client.Error as exc:
            code = getattr(exc.args[0], "code", 0)
            raise ValueError(f"Cannot prepare temporary Oracle owner (error {code}).") from None
        return database(directory, "oracle://" + owner + endpoint, load=True)
    finally:
        docker("rm", "--force", name)
