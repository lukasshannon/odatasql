"""Exercise automatic population from a paged loopback OData service."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote

import pytest

from odatasql.capture.generic import capture_service
from odatasql.populate import encode_field, populate


@pytest.fixture(params=["declared", "scalar", "collection", "collection-conflict"])
def service(request: pytest.FixtureRequest) -> Iterator[tuple[str, list[str], str]]:
    """Serve an independently constructed catalog with a declared foreign key."""
    metadata = b"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
<DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
<EntityType Name="Book"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Price" Type="Edm.Decimal" Scale="variable"/>
<Property Name="ShelfId" Type="Edm.Int32" Nullable="false"/>
<NavigationProperty Name="Shelf" Type="Demo.Shelf" Nullable="false">
<ReferentialConstraint Property="ShelfId" ReferencedProperty="Id"/></NavigationProperty></EntityType>
<EntityType Name="Shelf"><Key><PropertyRef Name="Id"/></Key>
<Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
<EntityContainer Name="Api"><EntitySet Name="Books" EntityType="Demo.Book"/>
<EntitySet Name="Shelves" EntityType="Demo.Shelf"/></EntityContainer>
</Schema></DataServices></Edmx>"""
    shape = request.param
    expansion: dict[str, bytes] = {}
    if shape != "declared":
        metadata = metadata.replace(
            b'<Property Name="ShelfId" Type="Edm.Int32" Nullable="false"/>', b""
        )
        metadata = metadata.replace(
            b'<ReferentialConstraint Property="ShelfId" ReferencedProperty="Id"/>', b""
        )
        metadata = metadata.replace(
            b'Name="Shelf" Type="Demo.Shelf" Nullable="false"', b'Name="Shelf" Type="Demo.Shelf"'
        )
    if shape == "scalar":
        expansion["/Books?$expand=Shelf"] = (
            b'{"value":[{"Id":1,"Shelf":{"Id":6}},{"Id":2,"Shelf":null}]}'
        )
    elif shape.startswith("collection"):
        metadata = metadata.replace(
            b'<NavigationProperty Name="Shelf" Type="Demo.Shelf">\n</NavigationProperty>', b""
        )
        metadata = metadata.replace(
            b'<EntityType Name="Shelf"><Key><PropertyRef Name="Id"/></Key>',
            b'<EntityType Name="Shelf"><Key><PropertyRef Name="Id"/></Key><NavigationProperty Name="Books" Type="Collection(Demo.Book)"/>',
        )
        metadata = metadata.replace(
            b'<EntityType Name="Book"><Key><PropertyRef Name="Id"/></Key>',
            b'<EntityType Name="Book"><Key><PropertyRef Name="Id"/><PropertyRef Name="Edition"/></Key><Property Name="Edition" Type="Edm.Int32" Nullable="false"/>',
        )
        metadata = (
            metadata.replace(
                b'http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"',
                b'http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0"',
            )
            .replace(
                b"http://docs.oasis-open.org/odata/ns/edm",
                b"http://schemas.microsoft.com/ado/2009/11/edm",
            )
            .replace(
                b'Name="Books" Type="Collection(Demo.Book)"',
                b'Name="Books" Relationship="Demo.ShelfBooks" FromRole="Shelf" ToRole="Book"',
            )
            .replace(
                b'<EntityContainer Name="Api">',
                b'<Association Name="ShelfBooks"><End Role="Shelf" Type="Demo.Shelf" Multiplicity="0..1"/>'
                b'<End Role="Book" Type="Demo.Book" Multiplicity="*"/></Association>'
                b'<EntityContainer Name="Api">',
            )
        )
        expansion["/Shelves?$expand=Books"] = (
            b'{"value":[{"Id":6,"Books":[{"Id":1,"Edition":2}],"Books@odata.nextLink":"/Shelves(6)/Books?page=2"},{"Id":7,"Books":[]}]}'
        )
        expansion["/Shelves(6)/Books?page=2"] = b'{"value":[{"Id":2,"Edition":3}]}'
        if shape == "collection-conflict":
            expansion["/Shelves?$expand=Books"] = expansion["/Shelves?$expand=Books"].replace(
                b'{"Id":7,"Books":[]}', b'{"Id":7,"Books":[{"Id":2,"Edition":3}]}'
            )
    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        """Return the listing, metadata and two pages of books."""

        def do_GET(self) -> None:
            calls.append(self.path)
            pages = {
                "/": json.dumps(
                    {"value": [{"name": name} for name in ("Books", "Shelves")]}
                ).encode(),
                "/$metadata": metadata,
                "/Books": b'{"value":[{"Id":1,"Price":1.234567890123456789,"ShelfId":6}],"@odata.nextLink":"?page=2"}',
                "/Books?page=2": b'{"value":[{"Id":2,"Price":null,"ShelfId":6}]}',
                "/Shelves": b'{"value":[{"Id":6}]}',
            }
            if shape != "declared":
                for route in ("/Books", "/Books?page=2"):
                    pages[route] = pages[route].replace(b',"ShelfId":6', b"")
            if shape.startswith("collection"):
                pages["/Books"] = pages["/Books"].replace(b'"Id":1', b'"Id":1,"Edition":2')
                pages["/Books?page=2"] = pages["/Books?page=2"].replace(
                    b'"Id":2', b'"Id":2,"Edition":3'
                )
                pages["/Shelves"] = b'{"value":[{"Id":6},{"Id":7}]}'
            pages.update(expansion)
            path = unquote(self.path)
            if path not in pages:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(pages[path])

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/", calls, shape
        finally:
            server.shutdown()
            worker.join()


def test_capture_and_populate(
    service: tuple[str, list[str], str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, calls, shape = service
    monkeypatch.setattr("odatasql.capture.client.time.sleep", lambda seconds: None)
    capture = capture_service(root, tmp_path / "capture", mode="check", delay=1, max_requests=3)
    database = tmp_path / "catalog.sqlite"
    if shape == "collection-conflict":
        with pytest.raises(ValueError, match="assign conflicting"):
            populate(capture, database, token="", page_limit=10)
        assert not database.exists()
        return
    with pytest.raises(ValueError, match="page limit"):
        populate(capture, database, token="", page_limit=1)
    assert not database.exists()
    result = subprocess.run(
        [sys.executable, "-m", "odatasql", "populate", str(capture), "--out", str(database)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert calls[-3:] == ["/Books", "/Books?page=2", "/Shelves"]
    with closing(sqlite3.connect(database)) as db:
        (fk,) = db.execute("PRAGMA foreign_key_list(Book)").fetchall()
        column = fk[3].replace('"', '""')
        assert db.execute(f'SELECT Id, Price, "{column}" FROM Book ORDER BY Id').fetchall() == [
            (1, "1.234567890123456789", 6),
            (2, None, None if shape == "scalar" else 6),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("wire", "stored"),
    [
        ("/Date(0)/", "1970-01-01T00:00:00.000"),
        ("/Date(-1)/", "1969-12-31T23:59:59.999"),
        ("/Date(0+0060)/", "1970-01-01T01:00:00.000"),
    ],
)
def test_legacy_verbose_datetime(wire: str, stored: str) -> None:
    assert encode_field({"type": "Edm.DateTime"}, wire, legacy=True) == stored
