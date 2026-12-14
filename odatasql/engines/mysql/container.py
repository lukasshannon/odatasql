"""Disposable loopback-only database for MySQL or MariaDB integration checks."""

import os
import secrets
import time
from pathlib import Path

from ..native.docker import docker
from .database import database, driver, settings

IMAGES = {"mysql": "mysql:8.4", "mariadb": "mariadb:11.4"}


def trial(directory: Path, dialect: str) -> dict:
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
    name = "odatasql-" + dialect + "-" + secrets.token_hex(10)
    password = secrets.token_hex(24)
    docker(
        "run",
        "--rm",
        "-d",
        "--name",
        name,
        "-p",
        "127.0.0.1::3306",
        "-e",
        "MYSQL_ROOT_HOST=%",
        "-e",
        "MYSQL_ROOT_PASSWORD",
        IMAGES[dialect],
        password=password,
        variable="MYSQL_ROOT_PASSWORD",
    )
    try:
        port = int(docker("port", name, "3306/tcp").removeprefix("127.0.0.1:"))
        uri = f"{dialect}://root:{password}@127.0.0.1:{port}"
        deadline = time.monotonic() + 120
        while True:
            try:
                with client.connect(**settings(uri, dialect)):
                    break
            except client.Error:
                if time.monotonic() >= deadline:
                    raise ValueError("Temporary database did not become ready.") from None
                time.sleep(1)
        return database(directory, uri, load=True)
    finally:
        docker("rm", "--force", name)
