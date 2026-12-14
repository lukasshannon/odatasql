"""Check relationship identity across metadata and optional companion indexes."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.recipe import compile_recipe


def model(*entities: tuple[str, str]) -> Model:
    """Build keyed entity types with the supplied navigation declarations."""
    declarations = []
    for name, members in entities:
        declarations.append(f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
            <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>""")
    return Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Catalog" Alias="C">
        {''.join(declarations)}</Schema></DataServices></Edmx>""")


def nav(name: str, target: str, partner: str | None = None, tag: str = "Membership") -> str:
    """Declare a navigation with the relationship ID read by a companion index."""
    partner_attr = f' Partner="{partner}"' if partner is not None else ""
    return f"""<NavigationProperty Name="{name}" Type="{target}"{partner_attr}>
        <Annotation Term="Semantics.RelationshipId" String="{tag}"/></NavigationProperty>"""


def index(*names: str) -> dict:
    """Create an index with one shelf-to-books association for each name."""
    return {
        "relationships": [
            {
                "id": name,
                "constraints": [],
                "ends": [
                    {"role": "shelf", "type": "C.Shelf", "multiplicity": "0..1"},
                    {"role": "book", "type": "C.Book", "multiplicity": "*"},
                ],
            }
            for name in names
        ]
    }


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize(
    ("members", "message"),
    [
        (nav("Books", "Collection(C.Shelf)"), "target"),
        (nav("Books", "Collection(C.Book)", "Other"), "partner"),
        (
            nav("Books", "Collection(C.Book)") + nav("Books", "Collection(C.Book)"),
            "Duplicate navigation",
        ),
        ("", "partner"),
    ],
)
def test_invalid_partner_graph_cannot_produce_a_recipe(
    indexed: bool, members: str, message: str
) -> None:
    catalog = model(
        ("Book", nav("Shelf", "C.Shelf", "Books") + nav("Other", "C.Shelf", tag="Other")),
        ("Shelf", members),
    )
    with pytest.raises(ValueError, match=message):
        compile_model(
            catalog, catalog.relationships(index("Membership", "Other") if indexed else None)
        )


def test_index_cannot_split_an_explicit_pair_into_independent_relationships() -> None:
    catalog = model(
        ("Book", nav("Shelf", "C.Shelf", "Books")),
        ("Shelf", nav("Books", "Collection(C.Book)", tag="Duplicate")),
    )
    with pytest.raises(ValueError, match="partner.*relationship ID"):
        catalog.relationships(index("Membership", "Duplicate"))


@pytest.mark.parametrize("reverse_declarations", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_one_to_one_delete_uses_declaring_end_regardless_of_order(
    reverse_declarations: bool, indexed: bool
) -> None:
    owner = nav("Book", "C.Book", "Shelf").replace(
        "<Annotation", '<OnDelete Action="Cascade"/><Annotation'
    )
    members = [("Shelf", owner), ("Book", nav("Shelf", "C.Shelf", "Book"))]
    catalog = model(*(reversed(members) if reverse_declarations else members))
    companion = index("Membership")
    ends = companion["relationships"][0]["ends"]
    ends[1]["multiplicity"] = "0..1"
    ends.reverse()  # Without fields either end can hold the unique foreign key.
    sql, report = compile_model(catalog, catalog.relationships(companion if indexed else None))
    (rel,) = report["relationships"]
    assert rel["on_delete"] == "Cascade"
    assert rel["navigation_sources"] == {
        "Catalog.Shelf.Book": "principal",
        "Catalog.Book.Shelf": "dependent",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shelf VALUES (7),(8)")
        db.execute("INSERT INTO Book VALUES (1,7),(2,8)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Book VALUES (3,7)")
        db.execute("DELETE FROM Book WHERE Id=2")
        assert db.execute("SELECT Id FROM Shelf ORDER BY Id").fetchall() == [(7,), (8,)]
        db.execute("DELETE FROM Shelf WHERE Id=7")
        assert db.execute("SELECT Id FROM Book").fetchall() == []


@pytest.mark.parametrize("reverse_declarations", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_one_sided_partner_yields_one_enforced_relationship(
    reverse_declarations: bool, indexed: bool
) -> None:
    members = [
        ("Book", nav("Shelf", "C.Shelf", "Books")),
        ("Shelf", nav("Books", "Collection(C.Book)")),
    ]
    catalog = model(*(reversed(members) if reverse_declarations else members))
    sql, report = compile_model(
        catalog, catalog.relationships(index("Membership") if indexed else None)
    )
    (relation,) = report["relationships"]
    assert relation["navigation_sources"] == {
        "Catalog.Shelf.Books": "principal",
        "Catalog.Book.Shelf": "dependent",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shelf VALUES (3)")
        db.execute("INSERT INTO Book VALUES (1,3),(2,3)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO Book VALUES (3,4)")


def test_link_column_mapping_can_traverse_a_self_association_in_both_directions() -> None:
    catalog = model(
        (
            "Book",
            nav("Citations", "Collection(C.Book)", "CitedBy")
            + nav("CitedBy", "Collection(C.Book)", "Citations"),
        )
    )
    sql, report = compile_model(catalog, catalog.relationships())
    (rel,) = report["relationships"]
    outgoing = rel["navigation_sources"]["Catalog.Book.Citations"]
    incoming = rel["navigation_sources"]["Catalog.Book.CitedBy"]
    assert {outgoing, incoming} == {"principal", "dependent"}
    assert rel["multiplicities"] == ["*", "*"]
    ((source, source_key),) = rel["link_columns"][outgoing]
    ((target, target_key),) = rel["link_columns"][incoming]
    assert source_key == target_key == "Id"
    link = '"' + rel["link_table"] + '"'
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Book VALUES (1),(2),(3)")
        db.execute(f'INSERT INTO {link}("{source}","{target}") VALUES (1,2),(1,3),(3,2)')
        assert db.execute(
            f'SELECT "{target}" FROM {link} WHERE "{source}"=1 ORDER BY 1'
        ).fetchall() == [(2,), (3,)]
        assert db.execute(
            f'SELECT "{source}" FROM {link} WHERE "{target}"=2 ORDER BY 1'
        ).fetchall() == [(1,), (3,)]


def test_legacy_navigation_uses_association_roles_for_direction() -> None:
    metadata = (
        Path(__file__).resolve().parents[2] / "examples/catalog-v3/metadata.edmx"
    ).read_bytes()
    catalog = Model(metadata)
    _, report = compile_model(catalog, catalog.relationships())
    by_id = {rel["id"]: rel for rel in report["relationships"]}
    assert by_id["Example.ItemPurchases"]["navigation_sources"] == {
        "Example.Item.Purchases": "principal",
        "Example.Purchase.Item": "dependent",
    }
    assert by_id["Example.Archive"]["navigation_sources"] == {}


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (
            '<Principal Role="Item"><PropertyRef Name="Id" /></Principal>',
            "",
            "requires Principal and Dependent roles",
        ),
        (
            '<Principal Role="Item"><PropertyRef Name="Id"',
            '<Principal Role="Item"><PropertyRef',
            r"Example\.ItemPurchases: role Item requires a Name on each PropertyRef",
        ),
        (
            '<Dependent Role="Purchase"><PropertyRef Name="ItemId"',
            '<Dependent Role="Purchase"><PropertyRef Name=" "',
            r"Example\.ItemPurchases: role Purchase requires a Name on each PropertyRef",
        ),
        (
            '<End Role="Item" Type="E.Item"',
            '<End Role="Item"',
            "ItemPurchases: association End requires a nonempty Type",
        ),
        (
            'Type="E.Item" Multiplicity="1"',
            'Type="E.Item"',
            "ItemPurchases: association End requires a nonempty Multiplicity",
        ),
        ('<End Role="Item"', '<End Role=" "', "ItemPurchases: empty association End Role"),
        ('<Principal Role="Item">', "<Principal>", "ItemPurchases: constraint roles must"),
        ('FromRole="Item"', 'FromRole="Missing"', "invalid navigation roles"),
        (
            'FromRole="Item" ToRole="Purchase"',
            'FromRole="Purchase" ToRole="Item"',
            "incompatible type",
        ),
        (
            'Relationship="E.ItemPurchases"',
            'Relationship="E.Unknown"',
            "Unresolved navigation association",
        ),
    ],
)
def test_legacy_navigation_requires_a_matching_association(
    old: str, new: str, message: str
) -> None:
    metadata = (
        Path(__file__).resolve().parents[2] / "examples/catalog-v3/metadata.edmx"
    ).read_text("utf-8")
    with pytest.raises(ValueError, match=message):
        Model(metadata.replace(old, new, 1)).relationships()


def test_companion_cannot_merge_two_navigations_on_one_end() -> None:
    """Two independently assignable shelf properties need distinct foreign keys."""
    catalog = model(("Shelf", ""), ("Book", nav("Home", "C.Shelf") + nav("Current", "C.Shelf")))
    with pytest.raises(ValueError, match="Membership.*navigation"):
        catalog.relationships(index("Membership"))
    catalog = model(
        ("Shelf", ""), ("Book", nav("Home", "C.Shelf") + nav("Current", "C.Shelf", tag="Location"))
    )
    sql, report = compile_model(catalog, catalog.relationships(index("Membership", "Location")))
    home, current = (rel["sql_columns"][0][0] for rel in report["relationships"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Shelf VALUES (1),(2)")
        db.execute(f'INSERT INTO Book (Id,"{home}","{current}") VALUES (5,1,2)')
        assert db.execute(f'SELECT "{home}","{current}" FROM Book').fetchone() == (1, 2)


def test_companion_reports_repeated_relationship_id_before_matching_navigations() -> None:
    catalog = model(("Shelf", ""), ("Book", nav("Home", "C.Shelf")))
    with pytest.raises(ValueError, match="Duplicate companion relationship ID: Membership"):
        catalog.relationships(index("Membership", "Membership"))


def test_companion_validates_even_an_end_without_a_navigation() -> None:
    """An unknown reverse multiplicity cannot silently impose uniqueness."""
    catalog = model(("Shelf", ""), ("Book", nav("Home", "C.Shelf")))
    companion = index("Membership")
    companion["relationships"][0]["ends"][1]["multiplicity"] = "many"
    with pytest.raises(ValueError, match="multiplicity.*many"):
        catalog.relationships(companion)


@pytest.mark.parametrize("reverse", [False, True])
def test_indexed_one_to_one_self_partners_have_opposite_directions(reverse: bool) -> None:
    """Distinct inverse properties let a reader traverse a unique self-FK in both directions."""
    members = [nav("Next", "C.Book", "Previous"), nav("Previous", "C.Book", "Next")]
    catalog = model(("Book", "".join(reversed(members) if reverse else members)))
    companion = index("Membership")
    for end in companion["relationships"][0]["ends"]:
        end.update(type="C.Book", multiplicity="0..1")
    sql, report = compile_model(catalog, catalog.relationships(companion))
    (rel,) = report["relationships"]
    assert set(rel["navigation_sources"].values()) == {"principal", "dependent"}
    ((foreign_key, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(f'INSERT INTO Book (Id,"{foreign_key}") VALUES (1,NULL),(2,1),(3,2)')
        assert db.execute(f'SELECT Id FROM Book WHERE "{foreign_key}"=2').fetchone() == (3,)


def test_companion_cannot_make_a_scalar_self_partner_many_valued() -> None:
    """The same navigation declaration describes both ends of a self-partner."""
    catalog = model(("Book", nav("Peer", "C.Book", "Peer")))
    companion = index("Membership")
    for end in companion["relationships"][0]["ends"]:
        end["type"] = "C.Book"
    with pytest.raises(ValueError, match="multiplicities disagree for a self-partner"):
        catalog.relationships(companion)


def test_default_legacy_roles_generate_the_same_recipe(tmp_path: Path) -> None:
    """Navigation, delete rules and HTML use the short type name of each unnamed end."""
    source = Path(__file__).resolve().parents[2] / "examples/catalog-v3/metadata.edmx"
    metadata = source.read_text("utf-8").replace(
        'Type="E.Item" Multiplicity="1" />',
        'Type="E.Item" Multiplicity="1"><OnDelete Action="Cascade"/></End>',
    )
    xml = tmp_path / "metadata.xml"
    explicit = tmp_path / "explicit"
    implicit = tmp_path / "implicit"
    xml.write_text(metadata)
    expected = compile_recipe(xml, explicit)
    xml.write_text(
        metadata.replace('<End Role="Item"', "<End").replace('<End Role="Purchase"', "<End")
    )
    actual = compile_recipe(xml, implicit)
    assert actual.pop("input_sha256") != expected.pop("input_sha256")
    assert actual.pop("source") != expected.pop("source")
    assert actual == expected
    for file in ("schema.sql", "schema.html", "schema.md"):
        assert (explicit / file).read_bytes() == (implicit / file).read_bytes()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((implicit / "schema.sql").read_text())
        db.execute("INSERT INTO Item(Id) VALUES (1)")
        db.execute('INSERT INTO Purchase(Id, ItemId, "Example.Archive_Id") VALUES (2,1,2)')
        db.execute("DELETE FROM Item WHERE Id=1")
        assert db.execute("SELECT Id FROM Purchase").fetchall() == []


@pytest.mark.parametrize(
    ("original", "changed", "error"),
    [
        ('<End Role="Copy"', '<End Role="Source"', "two association ends with distinct roles"),
        ('<Dependent Role="Purchase"', '<Dependent Role="Item"', "constraint roles"),
        ('<Dependent Role="Purchase"', '<Dependent Role="Missing"', "constraint roles"),
        ('<PropertyRef Name="ItemId" />', "", "nonempty PropertyRef"),
        (
            "</ReferentialConstraint>",
            "</ReferentialConstraint><ReferentialConstraint/>",
            "at most one",
        ),
        ("</Dependent>", "</Dependent><Dependent/>", "requires Principal and Dependent"),
    ],
)
def test_invalid_legacy_association_roles_and_fields(
    original: str, changed: str, error: str
) -> None:
    source = Path(__file__).resolve().parents[2] / "examples/catalog-v3/metadata.edmx"
    with pytest.raises(ValueError, match=error):
        Model(source.read_text("utf-8").replace(original, changed)).relationships()
