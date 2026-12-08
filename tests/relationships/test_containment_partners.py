"""Check containment partner multiplicities and ownership through entity inheritance."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def entity(name: str, members: str = "", *, base: str | None = None) -> str:
    if base:
        return f'<EntityType Name="{name}" BaseType="S.{base}">{members}</EntityType>'
    return f"""<EntityType Name="{name}"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{members}</EntityType>"""


def metadata(*declarations: str, version: str = "4.01") -> Model:
    return Model(
        f"""<edmx:Edmx Version="{version}" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Shop" Alias="S" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        {"".join(declarations)}</Schema></edmx:DataServices></edmx:Edmx>"""
    )


def contains(name: str, target: str, partner: str) -> str:
    return f'<NavigationProperty Name="{name}" Type="Collection(S.{target})" ContainsTarget="true" Partner="{partner}"/>'


@pytest.mark.parametrize("version", ["4.0", "4.01"])
@pytest.mark.parametrize("nullability", ["", 'Nullable="true"'])
def test_nonrecursive_containment_requires_an_owner(version: str, nullability: str) -> None:
    model = metadata(
        entity("Order", contains("Lines", "Line", "Order")),
        entity("Line", f'<NavigationProperty Name="Order" Type="S.Order" {nullability}/>'),
        version=version,
    )
    with pytest.raises(ValueError, match="Shop.Line.Order.*non-nullable"):
        model.relationships()


@pytest.mark.parametrize("kind", ["self", "base", "siblings"])
def test_recursive_containment_requires_a_nullable_parent(kind: str) -> None:
    target = {"self": "Folder", "base": "Node", "siblings": "Leaf"}[kind]
    children = contains("Children", target, "Parent")
    parent = '<NavigationProperty Name="Parent" Type="S.Folder" Nullable="false"/>'
    if kind == "self":
        model = metadata(entity("Folder", children + parent))
    elif kind == "base":
        model = metadata(entity("Node", parent), entity("Folder", children, base="Node"))
    else:
        model = metadata(
            entity("Node"),
            entity("Folder", children, base="Node"),
            entity("Leaf", parent, base="Node"),
        )
    with pytest.raises(ValueError, match=rf"Shop\.{target}\.Parent.*must be nullable"):
        model.relationships()


def test_required_containment_partner_is_a_typed_sqlite_foreign_key() -> None:
    model = metadata(
        entity("Box", contains("Parts", "Part", "Box")),
        entity("Part", '<NavigationProperty Name="Box" Type="S.Box" Nullable="false"/>'),
    )
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    ((owner, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Box (Id) VALUES (1)")
        with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
            db.execute('INSERT INTO Part ("@set", Id) VALUES (?,1)', ("Boxes(1)/Parts",))
        db.execute(f'INSERT INTO Part ("@set", Id, {q(owner)}) VALUES (?,1,1)', ("Boxes(1)/Parts",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def two_owners(*, siblings: bool, version: str, reverse: bool = False) -> Model:
    """Declare two inverse owner properties on one lineage or on separate branches."""
    first = entity("A", contains("Parts", "Part", "A"))
    second = entity("B", contains("Parts", "Other", "B"))
    a = '<NavigationProperty Name="A" Type="S.A" Nullable="false" Partner="Parts"/>'
    b = '<NavigationProperty Name="B" Type="S.B" Nullable="false" Partner="Parts"/>'
    parts = [
        entity("Part", a, base="Root"),
        entity("Other", b, base="Root" if siblings else "Part"),
    ]
    if reverse:
        parts.reverse()
    return metadata(first, second, entity("Root"), *parts, version=version)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("version", ["4.0", "4.01"])
def test_inherited_owner_partner_cannot_be_redeclared(version: str, reverse: bool) -> None:
    model = two_owners(siblings=False, version=version, reverse=reverse)
    with pytest.raises(ValueError, match="multiple containment partners") as error:
        model.relationships()
    assert "Shop.Part.A" in str(error.value) and "Shop.Other.B" in str(error.value)


def test_sibling_subtypes_can_declare_independent_owners_in_401() -> None:
    model = two_owners(siblings=True, version="4.01")
    sql, report = compile_model(model, model.relationships())
    assert set(report["containment_targets"]) == {"Shop.A.Parts", "Shop.B.Parts"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)


def test_40_restricts_explicit_owner_partners_across_the_hierarchy() -> None:
    model = two_owners(siblings=True, version="4.0")
    with pytest.raises(ValueError, match="multiple containment partners"):
        model.relationships()


@pytest.mark.parametrize("partner_first", [False, True])
@pytest.mark.parametrize("cascade", [False, True])
def test_recursive_scalar_companion_keeps_opposite_navigation_roles(
    partner_first: bool, cascade: bool
) -> None:
    tag = '<Annotation Term="Semantics.RelationshipId" String="OwnedNode"/>'
    delete = '<OnDelete Action="Cascade"/>' if cascade else ""
    child = f'<NavigationProperty Name="Child" Type="S.Node" ContainsTarget="true" Partner="Parent">{delete}{tag}</NavigationProperty>'
    parent = f'<NavigationProperty Name="Parent" Type="S.Node" Partner="Child">{tag}</NavigationProperty>'
    model = metadata(entity("Node", parent + child if partner_first else child + parent))
    index = {
        "relationships": [
            {
                "id": "OwnedNode",
                "ends": [
                    {"role": role, "type": "Shop.Node", "multiplicity": "0..1"}
                    for role in ("node", "related")
                ],
                "constraints": [],
            }
        ]
    }
    sql, report = compile_model(model, model.relationships(index))
    (rel,) = report["relationships"]
    roles = rel["navigation_sources"]
    assert set(roles.values()) == {"principal", "dependent"}
    assert "scope_binding" in report["containment_targets"]["Shop.Node.Child"]
    owner_is_principal = roles["Shop.Node.Child"] == "principal"
    fields = {target: q(source) for source, target in rel["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        root, child_scope = "Nodes", "Nodes(1)/Child"
        insert = 'INSERT INTO Node ("@set", Id) VALUES (?,1)'
        link = f'UPDATE Node SET {fields["@set"]}=?, {fields["Id"]}=1 WHERE "@set"=?'
        db.execute(insert, (root,))
        db.execute(insert, (child_scope,))
        db.execute(link, (root, child_scope) if owner_is_principal else (child_scope, root))
        if cascade:
            db.execute('DELETE FROM Node WHERE "@set"=?', (root,))
            assert db.execute("SELECT Id FROM Node").fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("version", ["4.0", "4.01"])
def test_complex_navigation_cannot_declare_a_partner(version: str) -> None:
    model = metadata(
        entity("Place"),
        '<ComplexType Name="Address">'
        '<NavigationProperty Name="Place" Type="S.Place" Partner="Address"/>'
        "</ComplexType>",
        version=version,
    )
    with pytest.raises(ValueError, match="Shop.Address.Place.*cannot declare Partner"):
        model.relationships()


def test_401_counts_inverse_properties_without_explicit_partner_attributes() -> None:
    inverse = '<NavigationProperty Name="A" Type="S.A" Nullable="false"/><NavigationProperty Name="B" Type="S.B" Nullable="false"/>'
    model = metadata(
        entity("A", contains("Parts", "Part", "A")),
        entity("B", contains("Parts", "Part", "B")),
        entity("Part", inverse),
    )
    with pytest.raises(
        ValueError, match=r"Shop.Part.*multiple containment partners.*Shop.Part.A.*Shop.Part.B"
    ):
        model.relationships()
