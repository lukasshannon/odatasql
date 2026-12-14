"""Run one verification in an isolated, short-lived PostgreSQL 17 container."""

import os
import secrets
import time
from pathlib import Path

from ..native.docker import docker
from .database import database, driver


def trial(directory: Path) -> dict:
    """Publish only a random loopback port and remove the container on every exit."""
    pg = driver()
    endpoint = os.getenv("DOCKER_HOST") or docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if (
        not endpoint.startswith(("unix:///", "npipe:////./"))
        or docker("info", "--format", "{{.OSType}}") != "linux"
    ):
        raise ValueError("A local Linux Docker engine is required.")
    name = "odatasql-pg-" + secrets.token_hex(10)
    password = secrets.token_hex(24)
    docker(
        "run",
        "--rm",
        "-d",
        "--name",
        name,
        "-p",
        "127.0.0.1::5432",
        "-e",
        "POSTGRES_PASSWORD",
        "postgres:17",
        password=password,
        variable="POSTGRES_PASSWORD",
    )
    try:
        port = int(docker("port", name, "5432/tcp").removeprefix("127.0.0.1:"))
        dsn = f"host=127.0.0.1 port={port} dbname=postgres user=postgres password={password}"
        deadline = time.monotonic() + 90
        while True:
            try:
                with pg.connect(dsn, connect_timeout=3):
                    break
            except pg.Error:
                if time.monotonic() >= deadline:
                    raise ValueError("PostgreSQL did not become ready.") from None
                time.sleep(1)
        return database(directory, dsn, load=True)
    finally:
        docker("rm", "--force", name)
