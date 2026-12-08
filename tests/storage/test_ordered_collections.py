"""Compile structural collection annotations and query their positions with stock SQLite."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html

CORE = "Org.OData.Core.V1"
CORE_REF = f'<Reference Uri="core.xml"><Include Namespace="{CORE}" Alias="C"/></Reference>'


def document(schema: str, refs: str = CORE_REF) -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">{refs}
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo" Alias="D">
      {schema}</Schema></DataServices></Edmx>"""


def recipe(
    properties: str,
    declarations: str = "",
    *,
    refs: str = CORE_REF,
    references: Mapping[str, str | bytes] | None = None,
) -> tuple[str, MappingReport]:
    entry = document(
        f"""<EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
        {declarations}""",
        refs,
    )
    model = Model(entry, references=references)
    return compile_model(model, model.relationships())


def tags(annotations: str = "") -> str:
    return f'<Property Name="Tags" Type="Collection(Edm.String)" Nullable="true">{annotations}</Property>'


def test_order_with_sparse_slots_duplicates_nulls_and_overlapping_entity_set_keys() -> None:
    sql, report = recipe(
        tags('<Annotation Term="C.Ordered"/>'),
        """
        <EntityContainer Name="Catalog"><EntitySet Name="Live" EntityType="D.Item"/>
        <EntitySet Name="Archive" EntityType="D.Item"/></EntityContainer>""",
    )
    (mapping,) = report["collections"]
    order = mapping["order"]
    assert order["partition_columns"] == mapping["owner_columns"]
    assert set(order["partition_columns"]) == {"owner__Id", "owner__@set"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for scope in ("Demo.Catalog/Live", "Demo.Catalog/Archive"):
            db.execute('INSERT INTO Item(Id,"@set") VALUES (1,?)', (scope,))
        live = "Demo.Catalog/Live"
        archive = "Demo.Catalog/Archive"
        db.executemany(
            'INSERT INTO Item__Tags(owner__Id,"owner__@set",ordinal,value) VALUES (1,?,?,?)',
            [(live, 90, "a"), (live, 20, None), (live, 5, "a"), (archive, 7, "z")],
        )
        query = f"""SELECT "{order['index_column']}", "{order['from_end_column']}", value
                    FROM "{order['view']}" WHERE "owner__@set"=? ORDER BY "@index" """
        assert db.execute(query, (live,)).fetchall() == [(0, -3, "a"), (1, -2, None), (2, -1, "a")]
        db.execute("DELETE FROM Item__Tags WHERE ordinal=5")
        assert db.execute(query, (live,)).fetchall() == [(0, -2, None), (1, -1, "a")]
        assert db.execute(query, (archive,)).fetchall() == [(0, -1, "z")]
        db.execute("DELETE FROM Item__Tags WHERE ordinal=7")
        assert db.execute(query, (archive,)).fetchall() == []


@pytest.mark.parametrize(
    ("annotations", "expected"),
    [
        ("", None),
        ('<Annotation Term="C.Ordered"><Bool> false </Bool></Annotation>', {"ordered": False}),
        ('<Annotation Term="C.PositionalInsert"/>', {"positional_insert": True}),
        (
            '<Annotation Term="C.Ordered" Qualifier="preview" Bool="true"/>',
            {"application": [{"term": "ordered", "qualifier": "preview", "value": True}]},
        ),
        (
            '<Annotation Term="C.Ordered" Path="Stable"/>',
            {"application": [{"term": "ordered", "qualifier": None, "value": None}]},
        ),
    ],
)
def test_order_requires_a_static_unqualified_promise(
    annotations: str, expected: dict | None
) -> None:
    sql, report = recipe(
        tags(annotations) + '<Property Name="Stable" Type="Edm.Boolean" Nullable="false"/>'
    )
    assert report["collections"][0].get("order") == expected
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("SELECT name FROM sqlite_schema WHERE type='view'").fetchall() == []


@pytest.mark.parametrize("invalid", ["0", "1", "yes", "True", ""])
def test_reject_invalid_csdl_boolean(invalid: str) -> None:
    with pytest.raises(ValueError, match="Invalid CSDL Bool"):
        recipe(tags(f'<Annotation Term="C.Ordered" Bool="{invalid}"/>'))


def test_reject_conflicting_expressions_on_one_annotation() -> None:
    with pytest.raises(ValueError, match="at most one annotation expression"):
        recipe(tags('<Annotation Term="C.Ordered" Bool="false"><Bool>true</Bool></Annotation>'))


def test_reject_duplicate_term_after_alias_and_target_resolution() -> None:
    with pytest.raises(ValueError, match="duplicate Org.OData.Core.V1.Ordered"):
        recipe(
            tags('<Annotation Term="C.Ordered"/>'),
            f"""<Annotations Target="D.Item/Tags">
               <Annotation Term="{CORE}.Ordered" Bool="false"/></Annotations>""",
        )


def test_external_annotation_on_reused_complex_type() -> None:
    refs = (
        CORE_REF
        + f'<Reference Uri="extra.xml"><IncludeAnnotations TermNamespace="{CORE}"/></Reference>'
    )
    external = document(
        """<Annotations Target="Demo.Box/Tags"><Annotation Term="C.Ordered"/>
                        <Annotation Term="C.PositionalInsert" Bool="false"/></Annotations>"""
    ).replace('Namespace="Demo" Alias="D"', 'Namespace="Extra"')
    sql, report = recipe(
        '<Property Name="Left" Type="D.Box"/><Property Name="Right" Type="D.Box"/>',
        f'<ComplexType Name="Box">{tags()}</ComplexType>',
        refs=refs,
        references={"extra.xml": external},
    )
    mappings = report["collections"]
    assert {m["property"] for m in mappings} == {"Left/Tags", "Right/Tags"}
    assert all(m["order"]["ordered"] and not m["order"]["positional_insert"] for m in mappings)
    assert len({m["order"]["view"] for m in mappings}) == 2
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for mapping in mappings:
            assert (
                db.execute(f"""SELECT "@index" FROM "{mapping['order']['view']}" """).fetchall()
                == []
            )


def test_entity_set_order_belongs_to_the_resource_and_follows_container_inheritance() -> None:
    model = Model(document("""
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityContainer Name="Catalog">
          <EntitySet Name="Live" EntityType="D.Item"><Annotation Term="C.Ordered"/></EntitySet>
          <EntitySet Name="Archive" EntityType="D.Item"/>
        </EntityContainer>
        <EntityContainer Name="Extended" Extends="D.Catalog"/>
        <Annotations Target="D.Catalog/Live"><Annotation Term="C.PositionalInsert"/></Annotations>
        <Annotations Target="D.Catalog/Archive"><Annotation Term="C.Ordered" Qualifier="preview"/></Annotations>
    """))
    sql, report = compile_model(model, model.relationships())
    for name in ("Demo.Catalog", "Demo.Extended"):
        resources = report["entity_containers"][name]["resources"]
        assert resources["Live"]["order"] == {"ordered": True, "positional_insert": True}
        assert resources["Archive"]["order"] == {
            "application": [{"term": "ordered", "qualifier": "preview", "value": True}]
        }
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
        assert html.count("Preserve the sequence when loading this set.") == 2
        assert html.count("ordering annotations require application evaluation.") == 2


def test_navigation_order_applies_to_each_source_and_each_partner_direction() -> None:
    model = Model(document("""
        <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <NavigationProperty Name="Uses" Type="Collection(D.Item)" Partner="UsedBy">
            <Annotation Term="C.Ordered"/>
          </NavigationProperty>
          <NavigationProperty Name="UsedBy" Type="Collection(D.Item)" Partner="Uses"/>
          <Property Name="Left" Type="D.Box"/><Property Name="Right" Type="D.Box"/>
        </EntityType>
        <ComplexType Name="Box"><NavigationProperty Name="Items" Type="Collection(D.Item)"/></ComplexType>
        <Annotations Target="D.Box/Items"><Annotation Term="C.Ordered"/></Annotations>
        <Annotations Target="D.Item/UsedBy"><Annotation Term="C.Ordered" Bool="false"/></Annotations>
    """))
    sql, report = compile_model(model, model.relationships())
    assert report["navigation_order"] == {
        "Demo.Item/Uses": {"ordered": True},
        "Demo.Item/UsedBy": {"ordered": False},
        "Demo.Box/Items": {"ordered": True},
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
        for member in ("Uses", "Left/Items", "Right/Items", "UsedBy"):
            row = html.split(f"<tr><td><code>{member}</code>", 1)[1].split("</tr>", 1)[0]
            assert ("Preserve the sequence separately for each source instance." in row) == (
                member != "UsedBy"
            )


def test_recursive_positions_are_scoped_to_one_member_of_one_parent() -> None:
    def nodes(name: str, annotation: str = "") -> str:
        return f'<Property Name="{name}" Type="Collection(D.Node)" Nullable="false">{annotation}</Property>'

    ordered = '<Annotation Term="C.Ordered"/>'
    sql, report = recipe(
        nodes("Roots", ordered),
        '<ComplexType Name="Node">'
        + nodes("Children", ordered)
        + nodes("Spares")
        + "</ComplexType>",
    )
    (mapping,) = report["collections"]
    members = mapping["recursion"]["members"]
    assert "order" not in members["Spares"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (1)")
        db.executemany(
            'INSERT INTO Item__Roots(owner__Id,"@node","@parent","@member",ordinal) VALUES (1,?,?,?,?)',
            [
                (1, 0, "", 20),
                (2, 0, "", 8),
                (3, 1, "Children", 13),
                (4, 1, "Spares", 5),
                (5, 1, "Children", 9),
                (6, 2, "Children", 22),
            ],
        )

        def positions(order: MappingReport) -> list[tuple[int, int, int]]:
            return db.execute(f"""SELECT "@node","@index","@index_from_end" FROM "{order['view']}"
                                  ORDER BY "@parent","@index" """).fetchall()

        assert positions(mapping["order"]) == [(2, 0, -2), (1, 1, -1)]
        assert positions(members["Children"]["order"]) == [(5, 0, -2), (3, 1, -1), (6, 0, -1)]


def test_entity_path_order_applies_only_to_the_targeted_complex_occurrence() -> None:
    """Use independent rules on inline siblings and on members of complex collection items."""
    sql, report = recipe(
        '<Property Name="Left" Type="D.Box"/><Property Name="Right" Type="D.Box"/>'
        '<Property Name="Boxes" Type="Collection(D.Box)"/>',
        f'<ComplexType Name="Box">{tags()}</ComplexType>'
        '<Annotations Target="D.Item/Left/Tags"><Annotation Term="C.Ordered"/></Annotations>'
        '<Annotations Target="D.Item/Boxes/Tags"><Annotation Term="C.Ordered"/></Annotations>',
    )
    mapped = {(row["owner_table"], row["property"]): row for row in report["collections"]}
    assert "order" not in mapped["Item", "Right/Tags"]
    assert "order" not in mapped["Item", "Boxes"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for key in [("Item", "Left/Tags"), ("Item__Boxes", "value/Tags")]:
            order = mapped[key]["order"]
            assert order["ordered"]
            assert db.execute(f"""SELECT "@index" FROM "{order['view']}" """).fetchall() == []


def test_complex_type_order_follows_occurrences_and_keeps_entity_override_local() -> None:
    """A nested rule follows a complex type into inline and repeated values."""
    sql, report = recipe(
        '<Property Name="Left" Type="D.Package"/><Property Name="Right" Type="D.Package"/>'
        '<Property Name="Packages" Type="Collection(D.Package)"/>',
        f'<ComplexType Name="Box">{tags()}</ComplexType>'
        '<ComplexType Name="Base"><Property Name="Box" Type="D.Box"/></ComplexType>'
        '<ComplexType Name="Package" BaseType="D.Base"/>'
        '<Annotations Target="D.Base/Box/Tags"><Annotation Term="C.Ordered" Bool="false"/>'
        '<Annotation Term="C.PositionalInsert"/></Annotations>'
        '<Annotations Target="D.Package/Box/Tags"><Annotation Term="C.Ordered"/></Annotations>'
        '<Annotations Target="D.Item/Left/Box/Tags"><Annotation Term="C.Ordered" Bool="false"/></Annotations>',
    )
    orders = {row["property"]: row["order"] for row in report["collections"] if "order" in row}
    assert orders["Left/Box/Tags"] == {"ordered": False, "positional_insert": True}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for path in ("Right/Box/Tags", "value/Box/Tags"):
            assert orders[path]["ordered"] and orders[path]["positional_insert"]
            assert (
                db.execute(f"""SELECT "@index" FROM "{orders[path]['view']}" """).fetchall() == []
            )


def test_recursive_member_path_orders_only_children_of_roots_for_the_same_owner() -> None:
    """IDs can repeat across owners and deeper nodes use the same physical member column."""
    sql, report = recipe(
        '<Property Name="Roots" Type="Collection(D.Node)" Nullable="false"/>',
        '<ComplexType Name="Node"><Property Name="Children" Type="Collection(D.Node)" Nullable="false">'
        '<Annotation Term="C.Ordered"/></Property>'
        '</ComplexType><Annotations Target="D.Item/Roots/Children"><Annotation Term="C.Ordered"/></Annotations>',
    )
    member = report["collections"][0]["recursion"]["members"]["Children"]
    order = member["root_occurrence"]["order"]
    paths = report["entities"]["Demo.Item"]["property_targets"]
    assert set(paths) == {"Id", "Roots", "Roots[]/Children"}
    targets = [(t["object"], t["column"]) for t in paths["Roots[]/Children"]]
    assert len(targets) == len(set(targets))
    for occurrence in (order, member["order"]):
        assert (occurrence["view"], occurrence["index_column"]) in targets
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Item VALUES (1),(2)")
        db.executemany(
            'INSERT INTO Item__Roots(owner__Id,"@node","@parent","@member",ordinal) VALUES (?,?,?,?,?)',
            [
                (1, 1, 0, "", 0),
                (1, 2, 1, "Children", 8),
                (1, 3, 1, "Children", 2),
                (1, 4, 2, "Children", 0),
                (2, 2, 0, "", 0),
                (2, 4, 2, "Children", 0),
            ],
        )
        rows = db.execute(f"""SELECT owner__Id,"@node","@index" FROM "{order['view']}"
                              ORDER BY owner__Id,"@index" """).fetchall()
        assert rows == [(1, 3, 0), (1, 2, 1), (2, 4, 0)]
        deeper = member["order"]["view"]
        assert db.execute(f'SELECT owner__Id,"@node","@index" FROM "{deeper}"').fetchall() == [
            (1, 4, 0)
        ]
