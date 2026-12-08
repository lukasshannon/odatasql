"""Check declared and unknown item nullability against writes to generated SQLite tables."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def metadata(schema: str, version: str = "4.01", refs: str = "", namespace: str = "Demo") -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="{version}">{refs}
       <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="{namespace}">
       {schema}</Schema></DataServices></Edmx>"""


def entity(members: str) -> str:
    return f"""<EntityType Name="Batch"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>"""


def compile_xml(
    xml: str | bytes, *, references: Mapping[str, str | bytes] | None = None
) -> tuple[str, MappingReport]:
    model = Model(xml, references=references)
    return compile_model(model, model.relationships())


@pytest.mark.parametrize("version", ["4.0", "4.01"])
@pytest.mark.parametrize(
    ("facet", "expected"), [("", None), (' Nullable="true"', True), (' Nullable="false"', False)]
)
def test_sqlite_and_mapping_preserve_declared_or_unknown_item_nullability(
    version: str, facet: str, expected: bool | None
) -> None:
    sql, report = compile_xml(
        metadata(entity(f'<Property Name="Labels" Type="Collection(Edm.String)"{facet}/>'), version)
    )
    (mapping,) = report["collections"]
    assert mapping["nullable_items"] is expected
    assert report.get("collection_nullability_warnings", []) == (
        [{"target": "Demo.Batch/Labels", "issue": "missing_nullable"}]
        if version == "4.01" and expected is None
        else []
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Batch VALUES (1)")
        assert db.execute("SELECT count(*) FROM Batch__Labels").fetchone() == (0,)
        stmt = "INSERT INTO Batch__Labels(owner__Id, ordinal, value) VALUES (1, 0, NULL)"
        if expected is False:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(stmt)
        else:
            db.execute(stmt)
            assert db.execute("SELECT value FROM Batch__Labels").fetchall() == [(None,)]


def test_mixed_version_recursive_branches_use_their_declaring_documents() -> None:
    entry = metadata(
        entity('<Property Name="Roots" Type="Collection(Shapes.Node)" Nullable="false"/>'),
        refs='<Reference Uri="types.xml"><Include Namespace="Shapes"/></Reference>',
    )
    shapes = metadata(
        """<ComplexType Name="Node"><Property Name="Label" Type="Edm.String" Nullable="false"/>
        <Property Name="Children" Type="Collection(Shapes.Node)"/>
        <Property Name="Leaves" Type="Collection(Shapes.Node)" Nullable="false"/></ComplexType>""",
        version="4.0",
        namespace="Shapes",
    )
    sql, report = compile_xml(entry, references={"types.xml": shapes})
    (mapping,) = report["collections"]
    assert mapping["nullable_items"] is False
    assert mapping["recursion"]["members"] == {
        "Children": {"nullable_items": None},
        "Leaves": {"nullable_items": False},
    }
    assert "collection_nullability_warnings" not in report
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Batch VALUES (1)")
        db.execute(
            """INSERT INTO Batch__Roots(owner__Id,ordinal,"@node",value__present,value__Label)
                      VALUES (1,0,1,1,'root')"""
        )
        insert = """INSERT INTO Batch__Roots(owner__Id,ordinal,"@node","@parent","@member",value__present)
                    VALUES (1,4,?,?,?,0)"""
        db.execute(insert, (2, 1, "Children"))
        for invalid in [(3, 1, "Leaves"), (4, 2, "Children"), (5, 0, "")]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, invalid)


def test_reused_external_property_reports_one_omission_in_its_defining_version() -> None:
    entry = metadata(
        entity('<Property Name="A" Type="Shapes.Box"/><Property Name="B" Type="Shapes.Box"/>'),
        version="4.0",
        refs='<Reference Uri="types.xml"><Include Namespace="Shapes"/></Reference>',
    )
    shapes = metadata(
        '<ComplexType Name="Box"><Property Name="Codes" Type="Collection(Edm.Int32)"/></ComplexType>',
        namespace="Shapes",
    )
    _, report = compile_xml(entry, references={"types.xml": shapes})
    assert report["collection_nullability_warnings"] == [
        {"target": "Shapes.Box/Codes", "issue": "missing_nullable"}
    ]
    assert [(c["property"], c["nullable_items"]) for c in report["collections"]] == [
        ("A/Codes", None),
        ("B/Codes", None),
    ]


def test_unknown_root_allows_null_while_required_descendants_reject_it() -> None:
    sql, report = compile_xml(
        metadata(
            entity('<Property Name="Roots" Type="Collection(Demo.Node)"/>')
            + """<ComplexType Name="Node"><Property Name="Children" Type="Collection(Demo.Node)" Nullable="false"/>
        </ComplexType>"""
        )
    )
    (mapping,) = report["collections"]
    assert mapping["recursion"]["root_nullable_items"] is None
    assert report["collection_nullability_warnings"] == [
        {"target": "Demo.Batch/Roots", "issue": "missing_nullable"}
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Batch VALUES (1)")
        db.execute("""INSERT INTO Batch__Roots(owner__Id,ordinal,"@node",value__present)
                      VALUES (1,0,1,0),(1,1,2,1)""")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO Batch__Roots(owner__Id,ordinal,"@node","@parent","@member",value__present)
                          VALUES (1,0,3,2,'Children',0)"""
            )


@pytest.mark.parametrize("value", ["true", "false"])
def test_forbidden_facet_on_navigation_collections_is_reported_without_changing_the_relationship(
    value: str,
) -> None:
    nav = '<NavigationProperty Name="Related" Type="Collection(Demo.Batch)"'
    baseline, baseline_report = compile_xml(metadata(entity(nav + "/>")))
    sql, report = compile_xml(metadata(entity(nav + f' Nullable="{value}"/>')))
    assert report["collection_nullability_warnings"] == [
        {
            "target": "Demo.Batch/Related",
            "issue": "nullable_on_navigation_collection",
            "value": value,
        }
    ]
    assert sql == baseline
    assert report["relationships"] == baseline_report["relationships"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Batch(Id) VALUES (1)")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("kind", "type_name", "nullable", "error"),
    [
        ("Property", "Edm.Int32", "no", "invalid Nullable"),
        ("Property", "Collection(Edm.String)", "True", "invalid Nullable"),
        ("NavigationProperty", "Demo.Batch", "sometimes", "invalid Nullable"),
        ("NavigationProperty", "Collection(Demo.Batch)", "maybe", "invalid Nullable"),
    ],
)
def test_reject_malformed_nullability_at_the_source_property(
    kind: str, type_name: str, nullable: str, error: str
) -> None:
    with pytest.raises(ValueError, match=f"Demo.Batch/Values: .*{error}"):
        compile_xml(
            metadata(entity(f'<{kind} Name="Values" Type="{type_name}" Nullable="{nullable}"/>'))
        )
