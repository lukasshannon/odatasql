"""Load default media streams independently of their entity records using stock SQLite."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.edm import Stream
from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def recipe(types: str, version: str = "4.01") -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Gallery" Alias="G">
        {types}</Schema></DataServices></Edmx>"""
    )
    return compile_model(model, model.relationships())


PHOTO = """<EntityType Name="Photo" HasStream="true"><Key><PropertyRef Name="Id"/><PropertyRef Name="Album"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Album" Type="Edm.String" Nullable="false"/>
    <Property Name="Preview" Type="Edm.Stream"/></EntityType>"""


def test_media_bytes_metadata_only_rows_shared_set_keys_and_cascades() -> None:
    sql, report = recipe(
        PHOTO + """<EntityContainer Name="Gallery"><EntitySet Name="Live" EntityType="G.Photo"/>
        <EntitySet Name="Archive" EntityType="G.Photo"/></EntityContainer>"""
    )
    mapping = report["entities"]["Gallery.Photo"]["media_stream"]
    assert mapping["owner_table"] == "Photo"
    assert mapping["owner_columns"] == {
        "@set": "owner__@set",
        "Id": "owner__Id",
        "Album": "owner__Album",
    }
    assert set(mapping["control_columns"]) == {
        "mediaReadLink",
        "mediaEditLink",
        "mediaContentType",
        "mediaEtag",
    }
    assert report["summary"]["media_stream_tables"] == 1
    live, archive = "Gallery.Gallery/Live", "Gallery.Gallery/Archive"
    table = '"' + mapping["table"] + '"'
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            'INSERT INTO Photo(Id,Album,"@set",Preview) VALUES (2,?,?,?)',
            [("x", live, b"preview"), ("x", archive, None)],
        )
        owner = '("owner__@set",owner__Id,owner__Album'
        cols = mapping["control_columns"]
        db.execute(
            f'INSERT INTO {table}{owner},"{cols["mediaReadLink"]}","{cols["mediaEtag"]}") VALUES (?,2,?,?,?)',
            (live, "x", "Photos(2)/$value", 'W/"v1"'),
        )
        content = '"' + mapping["value_column"] + '"'
        assert db.execute(f"SELECT {content} FROM {table}").fetchone() == (None,)
        db.execute(f"INSERT INTO {table}{owner},{content}) VALUES (?,2,?,?)", (archive, "x", b""))
        db.execute(
            f'UPDATE {table} SET {content}=?, "{mapping["content_type_column"]}"=?, '
            f'"{cols["mediaContentType"]}"=? WHERE "owner__@set"=?',
            (Stream.from_base64url("AP8"), "image/png", "application/octet-stream", live),
        )
        metadata = db.execute(
            f'SELECT "{cols["mediaEtag"]}","{cols["mediaReadLink"]}","{cols["mediaContentType"]}",'
            f'"{mapping["content_type_column"]}" FROM {table} WHERE "owner__@set"=?',
            (live,),
        ).fetchone()
        assert metadata == ('W/"v1"', "Photos(2)/$value", "application/octet-stream", "image/png")
        assert db.execute(f'SELECT {content} FROM {table} ORDER BY "owner__@set"').fetchall() == [
            (b"",),
            (b"\x00\xff",),
        ]
        assert db.execute('SELECT Preview FROM Photo WHERE "@set"=?', (live,)).fetchone() == (
            b"preview",
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE {table} SET {content}=?", ("invalid",))
        for scope, album in [(live, "x"), (live, "unknown"), ("other", "x")]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT INTO {table}{owner}) VALUES (?,2,?)", (scope, album))
        db.execute('DELETE FROM Photo WHERE "@set"=?', (live,))
        assert db.execute(f"SELECT {content} FROM {table}").fetchall() == [(b"",)]


@pytest.mark.parametrize(
    ("version", "derived_flag", "warning"),
    [("4.0", "", False), ("4.01", 'HasStream="true"', False), ("4.01", "", True)],
)
def test_inheritance_uses_a_single_stream_for_the_logical_entity(
    version: str, derived_flag: str, warning: bool
) -> None:
    sql, report = recipe(
        PHOTO + f'<EntityType Name="Portrait" BaseType="G.Photo" {derived_flag}/>', version
    )
    base = report["entities"]["Gallery.Photo"]["media_stream"]
    assert report["entities"]["Gallery.Portrait"]["media_stream"] == base
    assert report["summary"]["media_stream_tables"] == 1
    assert report.get("missing_has_stream", []) == (["Gallery.Portrait"] if warning else [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Photo(Id,Album) VALUES (2,'x')")
        db.execute("INSERT INTO Portrait VALUES (2,'x')")
        db.execute(
            f"""INSERT INTO "{base['table']}"(owner__Id,owner__Album,"{base['value_column']}")
                       VALUES (2,'x',X'01')"""
        )
        db.commit()


def test_keyless_root_retains_stream_when_subtype_introduces_key() -> None:
    sql, report = recipe("""<EntityType Name="Media" Abstract="true" HasStream="true"/>
       <EntityType Name="Photo" BaseType="G.Media" HasStream="true"><Key><PropertyRef Name="Code"/></Key>
       <Property Name="Code" Type="Edm.String" Nullable="false"/></EntityType>""")
    stream = report["entities"]["Gallery.Photo"]["media_stream"]
    assert stream["owner_columns"] == {"@id": "owner__@id"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Media VALUES ('local')")
        db.execute("""INSERT INTO Photo(Code,"@id") VALUES ('P1','local')""")
        db.execute(
            f"""INSERT INTO "{stream['table']}"("owner__@id","{stream['value_column']}") VALUES ('local',X'42')"""
        )
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("base_flag", "derived_flag"),
    [("false", "true"), ("true", "false"), ("true", "maybe"), ("1", "true")],
)
def test_invalid_modern_media_declaration_names_the_type(base_flag: str, derived_flag: str) -> None:
    with pytest.raises(ValueError, match=r"Gallery\.(Photo|Portrait).*HasStream"):
        recipe(
            PHOTO.replace('HasStream="true"', f'HasStream="{base_flag}"')
            + f'<EntityType Name="Portrait" BaseType="G.Photo" HasStream="{derived_flag}"/>'
        )


@pytest.mark.parametrize(("base_version", "derived_version"), [("4.01", "4.0"), ("4.0", "4.01")])
def test_external_media_type_uses_the_version_of_each_declaring_document(
    base_version: str, derived_version: str
) -> None:
    template = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">{references}
        <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="{ns}">{types}
        </Schema></DataServices></Edmx>"""
    base = template.format(version=base_version, references="", ns="Media", types=PHOTO)
    entry = template.format(
        version=derived_version,
        ns="Archive",
        references='<Reference Uri="media.xml"><Include Namespace="Media" Alias="M"/></Reference>',
        types='<EntityType Name="Portrait" BaseType="M.Photo"/>',
    )
    model = Model(entry, references={"media.xml": base})
    _, report = compile_model(model, model.relationships())
    assert (
        report["entities"]["Archive.Portrait"]["media_stream"]
        == report["entities"]["Media.Photo"]["media_stream"]
    )
    assert report.get("missing_has_stream", []) == (
        ["Archive.Portrait"] if derived_version == "4.01" else []
    )


def test_legacy_namespaced_media_flag_can_start_a_stream_on_a_subtype() -> None:
    model = Model(
        """<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx" Version="1.0"><DataServices>
      <Schema Namespace="Old" xmlns="http://schemas.microsoft.com/ado/2009/11/edm"
          xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata" xmlns:ext="urn:other">
        <EntityType Name="Record" Abstract=" 1 " ext:HasStream="true"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Image" BaseType="Old.Record" m:HasStream=" 1 "/>
        <EntityType Name="Thumbnail" BaseType="Old.Image"/></Schema></DataServices></Edmx>"""
    )
    sql, report = compile_model(model, model.relationships())
    entities = report["entities"]
    assert entities["Old.Record"]["abstract"] is True
    assert "media_stream" not in entities["Old.Record"]
    stream = entities["Old.Image"]["media_stream"]
    assert stream["owner_table"] == "Image"
    assert stream == entities["Old.Thumbnail"]["media_stream"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Record VALUES (1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f'INSERT INTO "{stream["table"]}"(owner__Id) VALUES (1)')
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute("INSERT INTO Image VALUES (1)")
        db.execute(f'INSERT INTO "{stream["table"]}"(owner__Id,content) VALUES (1,?)', (b"image",))
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
