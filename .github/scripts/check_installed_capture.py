"""Exercise both installed console scripts against a loopback catalog service."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread


def check_capture(example: Path, directory: Path) -> None:
    """Capture a live service and load its sample rows with the server offline."""
    service = directory / "service"
    service.mkdir()
    metadata = (example / "metadata.edmx").read_bytes()
    (service / "$metadata").write_bytes(metadata)
    (service / "index.html").write_text(
        json.dumps({"value": [{"name": "Items", "kind": "EntitySet", "url": "Items"}]}),
        encoding="utf8",
    )
    handler = partial(SimpleHTTPRequestHandler, directory=str(service))
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            subprocess.run(
                [
                    "odata-sql",
                    "capture",
                    "--service-url",
                    f"http://127.0.0.1:{server.server_port}/",
                    "--mode",
                    "check",
                    "--out",
                    "capture",
                    "--delay",
                    "1",
                ],
                cwd=directory,
                check=True,
                timeout=30,
            )
        finally:
            server.shutdown()
            worker.join()

    assert (directory / "capture/raw/metadata.xml").read_bytes() == metadata
    inventory = subprocess.check_output(
        ["odata-sql", "inspect", "capture"], cwd=directory, timeout=30
    )
    assert "Example.Item" in json.loads(inventory)["types"]
    subprocess.run(
        ["odatasql", "compile", "capture", "--out", "recipe"], cwd=directory, check=True, timeout=30
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((directory / "recipe/schema.sql").read_text(encoding="utf8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf8"))
        assert db.execute("SELECT count(*) FROM Item__Tags").fetchone() == (1,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


if __name__ == "__main__":
    with TemporaryDirectory() as staging:
        check_capture(Path(sys.argv[1]).resolve(), Path(staging))
