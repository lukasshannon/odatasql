"""Enforce the property equalities declared at both ends of one navigation."""

import sqlite3
from contextlib import closing
from xml.etree.ElementTree import SubElement

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html
from odatasql.sqlite.storage.columns import q


def metadata(
    *,
    reverse: bool = False,
    nested: bool = False,
    inverse_key: bool = False,
    required: bool = False,
) -> Model:
    tag = '<Annotation Term="Semantics.RelationshipId" String="Pair"/>'
    inverse = "PeerId" if inverse_key else "Code"
    referenced = "Id" if inverse_key else "Tag"
    nullable = ' Nullable="false"' if required else ""
    back = f'<NavigationProperty Name="Owner" Type="C.A"{nullable}><ReferentialConstraint Property="{inverse}" ReferencedProperty="{referenced}"/>{tag}</NavigationProperty>'
    partner = "Info/Owner" if nested else "Owner"
    forward = f'<NavigationProperty Name="Peer" Type="C.B" Partner="{partner}"><ReferentialConstraint Property="PeerId" ReferencedProperty="Id"/>{tag}</NavigationProperty>'
    key = (
        '<Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>'
    )
    members = (
        '<Property Name="Code" Type="Edm.String"/><Property Name="PeerId" Type="Edm.Int32"/>' + back
    )
    decls = [
        f'<EntityType Name="A">{key}<Property Name="PeerId" Type="Edm.Int32"/><Property Name="Tag" Type="Edm.String"/>{forward}</EntityType>',
        f'<EntityType Name="B">{key}'
        + ('<Property Name="Info" Type="C.Info"/>' if nested else members)
        + "</EntityType>",
    ]
    if nested:
        decls.append(f'<ComplexType Name="Info">{members}</ComplexType>')
    if reverse:
        decls.reverse()
    return document("".join(decls))


def document(declarations: str) -> Model:
    return Model(
        f"""<edmx:Edmx Version="4.01" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">
        <edmx:DataServices><Schema Namespace="Catalog" Alias="C" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        {declarations}</Schema></edmx:DataServices></edmx:Edmx>"""
    )


def companion(*, inverse: bool = False, nested: bool = False) -> dict:
    prefix = "Info/" if nested else ""
    return {
        "relationships": [
            {
                "id": "Pair",
                "ends": [
                    {"role": "a", "type": "Catalog.A", "multiplicity": "0..1"},
                    {"role": "b", "type": "Catalog.B", "multiplicity": "0..1"},
                ],
                "principal": "a" if inverse else "b",
                "dependent": "b" if inverse else "a",
                "constraints": (
                    [{"dependent": prefix + "Code", "principal": "Tag"}]
                    if inverse
                    else [{"dependent": "PeerId", "principal": "Id"}]
                ),
            }
        ]
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_partner_equality_is_enforced_on_both_tables(
    reverse: bool, nested: bool, indexed: bool
) -> None:
    model = metadata(reverse=reverse, nested=nested)
    sql, report = compile_model(
        model, model.relationships(companion(nested=nested) if indexed else None)
    )
    (relation,) = report["relationships"]
    code = "Info__Code" if nested else "Code"
    columns = ["Info__present", code] if nested else [code]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            f"INSERT INTO B (Id,{','.join(map(q,columns))}) VALUES (1,{'1,' if nested else ''}'red')"
        )
        db.execute("INSERT INTO A (Id,PeerId,Tag) VALUES (9,1,'red')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE A SET Tag='blue' WHERE Id=9")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE B SET {q(code)}='blue' WHERE Id=1")
        assert relation["sql_columns"] == [("PeerId", "Id")]
        assert relation["value_constraints"][0]["columns"] == ["Tag", code]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reciprocal_keys_require_the_same_pair_at_commit() -> None:
    model = metadata(inverse_key=True)
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("INSERT INTO B (Id,PeerId) VALUES (1,7)")
        with db:
            db.execute("INSERT INTO B (Id,PeerId) VALUES (1,7),(2,NULL)")
            db.execute("INSERT INTO A (Id,PeerId) VALUES (7,1)")
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE A SET PeerId=NULL WHERE Id=7")
        with db:
            db.execute("UPDATE A SET PeerId=NULL WHERE Id=7")
            db.execute("UPDATE B SET PeerId=NULL WHERE Id=1")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("nested", [False, True])
def test_companion_can_choose_the_nonkey_declaration_as_its_fk_direction(nested: bool) -> None:
    model = metadata(nested=nested)
    sql, report = compile_model(model, model.relationships(companion(inverse=True, nested=nested)))
    (relation,) = report["relationships"]
    assert relation["dependent"] == "Catalog.B"
    assert relation["partner_constraints"] == [("PeerId", "Id")]
    ((reference, _),) = relation["sql_columns"]
    code = "Info__Code" if nested else "Code"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("INSERT INTO A (Id,PeerId,Tag) VALUES (3,8,'x')")
        with db:
            db.execute("INSERT INTO A (Id,PeerId,Tag) VALUES (3,8,'x')")
            fields = [q(reference), q(code)] + (["Info__present"] if nested else [])
            values = [3, "x"] + ([1] if nested else [])
            db.execute(
                f"INSERT INTO B (Id, {','.join(fields)}) VALUES (8,{','.join('?' for _ in fields)})",
                values,
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_required_inverse_is_conditional_on_the_enclosing_complex_value() -> None:
    model = metadata(required=True, nested=True)
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            db.execute("INSERT INTO B (Id) VALUES (1)")
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE B SET Info__present=1")
        with db:
            db.execute("UPDATE B SET Info__present=1, Info__Code='red'")
            db.execute("INSERT INTO A (Id,PeerId,Tag) VALUES (7,1,'red')")
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("DELETE FROM A")
        with db:
            db.execute("DELETE FROM A")
            db.execute("UPDATE B SET Info__present=0, Info__Code=NULL")


@pytest.mark.parametrize("indexed", [False, True])
def test_two_ends_of_a_symmetric_self_reference_are_reciprocal(indexed: bool) -> None:
    model = document("""<EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="PeerId" Type="Edm.Int32"/>
      <NavigationProperty Name="Peer" Type="C.Node" Partner="Peer">
        <ReferentialConstraint Property="PeerId" ReferencedProperty="Id"/><OnDelete Action="Cascade"/>
        <Annotation Term="Semantics.RelationshipId" String="Pair"/>
      </NavigationProperty></EntityType>""")
    index = companion()
    for end in index["relationships"][0]["ends"]:
        end["type"] = "Catalog.Node"
    sql, report = compile_model(model, model.relationships(index if indexed else None))
    (relation,) = report["relationships"]
    assert relation["navigation_sources"] == {"Catalog.Node.Peer": None}
    assert relation["on_delete"] == relation["on_dependent_delete"] == "Cascade"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Node (Id,PeerId) VALUES (1,2),(2,1),(3,NULL)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Node SET PeerId=3 WHERE Id=1")
        db.execute("DELETE FROM Node WHERE Id=2")
        assert db.execute("SELECT Id FROM Node").fetchall() == [(3,)]


def test_reciprocal_composite_keys_preserve_set_identity_and_reject_partial_keys() -> None:
    model = document(
        """<EntityType Name="A"><Key><PropertyRef Name="X"/><PropertyRef Name="Y"/></Key>
        <Property Name="X" Type="Edm.Int32" Nullable="false"/><Property Name="Y" Type="Edm.Int32" Nullable="false"/>
        <Property Name="BX" Type="Edm.Int32"/><Property Name="BY" Type="Edm.Int32"/>
        <NavigationProperty Name="Peer" Type="C.B" Partner="Owner">
           <ReferentialConstraint Property="BX" ReferencedProperty="X"/><ReferentialConstraint Property="BY" ReferencedProperty="Y"/>
        </NavigationProperty></EntityType>
        <EntityType Name="B"><Key><PropertyRef Name="X"/><PropertyRef Name="Y"/></Key>
        <Property Name="X" Type="Edm.Int32" Nullable="false"/><Property Name="Y" Type="Edm.Int32" Nullable="false"/>
        <Property Name="AX" Type="Edm.Int32"/><Property Name="AY" Type="Edm.Int32"/>
        <NavigationProperty Name="Owner" Type="C.A"><ReferentialConstraint Property="AX" ReferencedProperty="X"/>
        <ReferentialConstraint Property="AY" ReferencedProperty="Y"/></NavigationProperty></EntityType>
        <EntityContainer Name="Service"><EntitySet Name="Local" EntityType="C.B"/><EntitySet Name="Remote" EntityType="C.B"/></EntityContainer>"""
    )
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    scope = q(next(child for child, parent in relation["sql_columns"] if parent == "@set"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("""INSERT INTO B ("@set",X,Y,AX) VALUES ('Catalog.Service/Local',1,2,3)""")
        with db:
            db.execute("""INSERT INTO B ("@set",X,Y,AX,AY) VALUES ('Catalog.Service/Local',1,2,3,4),
                         ('Catalog.Service/Remote',1,2,NULL,NULL)""")
            db.execute(
                f"INSERT INTO A (X,Y,BX,BY,{scope}) VALUES (3,4,1,2,'Catalog.Service/Local')"
            )
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute('UPDATE B SET AX=3, AY=4 WHERE "@set"=?', ("Catalog.Service/Remote",))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("attribute", ["Property", "ReferencedProperty"])
def test_nested_partner_must_identify_both_constraint_paths(indexed: bool, attribute: str) -> None:
    model = metadata(nested=True)
    constraint = model.elements["Catalog.Info"].find(
        "{*}NavigationProperty/{*}ReferentialConstraint"
    )
    assert constraint is not None
    del constraint.attrib[attribute]
    with pytest.raises(
        ValueError, match=f"Info/Owner: ReferentialConstraint requires a nonempty {attribute} path"
    ):
        model.relationships(companion(nested=True) if indexed else None)


def test_companion_validates_the_combined_constraints() -> None:
    model = metadata(nested=True)
    index = companion(nested=True)
    constraints = index["relationships"][0]["constraints"]
    constraints.append({"dependent": "Tag", "principal": "Info/Code"})
    constraints.reverse()
    (relation,) = model.relationships(index)
    assert relation.equalities() == [("PeerId", "Id"), ("Tag", "Info/Code")]
    constraints[0]["principal"] = "Info/PeerId"
    with pytest.raises(ValueError, match="companion fields disagree"):
        model.relationships(index)


def test_set_null_includes_values_declared_only_by_the_inverse() -> None:
    model = metadata()
    inverse = model.entities["Catalog.B"].find("{*}NavigationProperty")
    assert inverse is not None
    SubElement(inverse, inverse.tag.replace("NavigationProperty", "OnDelete"), Action="SetNull")
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO B (Id,Code) VALUES (1,'blue'),(2,'blue')")
        db.execute("INSERT INTO A (Id,PeerId,Tag) VALUES (7,1,'blue'),(8,2,'blue')")
        db.execute("DELETE FROM B WHERE Id=1")
        assert db.execute("SELECT Id,PeerId,Tag FROM A ORDER BY Id").fetchall() == [
            (7, None, None),
            (8, 2, "blue"),
        ]


def test_repeated_fk_field_can_identify_only_a_matching_composite_key() -> None:
    model = document("""<EntityType Name="A"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Edm.Int32"/>
        <NavigationProperty Name="Peer" Type="C.B" Partner="Owner">
          <ReferentialConstraint Property="Code" ReferencedProperty="X"/>
          <ReferentialConstraint Property="Code" ReferencedProperty="Y"/></NavigationProperty></EntityType>
        <EntityType Name="B"><Key><PropertyRef Name="X"/><PropertyRef Name="Y"/></Key>
        <Property Name="X" Type="Edm.Int32" Nullable="false"/><Property Name="Y" Type="Edm.Int32" Nullable="false"/>
        <Property Name="AId" Type="Edm.Int32"/>
        <NavigationProperty Name="Owner" Type="C.A"><ReferentialConstraint Property="AId" ReferencedProperty="Id"/>
        </NavigationProperty></EntityType>""")
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    assert len({target for _, target in relation["inverse_sql_columns"]}) == 2
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            db.execute("INSERT INTO B (X,Y,AId) VALUES (1,1,5),(1,2,NULL)")
            db.execute("INSERT INTO A (Id,Code) VALUES (5,1)")
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("UPDATE B SET AId=5 WHERE X=1 AND Y=2")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("partial_key", [False, True])
def test_self_partner_requires_the_exact_reverse_reference(
    indexed: bool, partial_key: bool
) -> None:
    """An inferred or partial FK must lead back to the same row, including its set."""
    constraint = (
        '<ReferentialConstraint Property="PeerId" ReferencedProperty="Id"/>' if partial_key else ""
    )
    model = document(f"""<EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="PeerId" Type="Edm.Int32"/>
      <NavigationProperty Name="Peer" Type="C.Node" Partner="Peer">{constraint}
        <Annotation Term="Semantics.RelationshipId" String="Pair"/>
      </NavigationProperty></EntityType>
      <EntityContainer Name="Api"><EntitySet Name="East" EntityType="C.Node"/>
        <EntitySet Name="West" EntityType="C.Node"/></EntityContainer>""")
    index = companion()
    rel = index["relationships"][0]
    for end in rel["ends"]:
        end["type"] = "Catalog.Node"
    rel["constraints"] = [{"dependent": "PeerId", "principal": "Id"}] if partial_key else []
    sql, report = compile_model(model, model.relationships(index if indexed else None))
    (mapping,) = report["relationships"]
    assert mapping["self_partner"] is True
    target = {parent: q(child) for child, parent in mapping["sql_columns"]}
    east, west = "Catalog.Api/East", "Catalog.Api/West"
    assign = f'UPDATE Node SET {target["@set"]}=?, {target["Id"]}=? WHERE "@set"=? AND Id=?'
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            db.executemany(
                'INSERT INTO Node ("@set",Id) VALUES (?,?)', [(east, 1), (east, 2), (west, 1)]
            )
        db.row_factory = sqlite3.Row
        assert "Each linked row must point back" in schema_html(db, model, report)
        # Existing targets and unique references alone would permit this three-cycle.
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("PRAGMA defer_foreign_keys = ON")
            db.executemany(assign, [(west, 1, east, 1), (east, 2, west, 1), (east, 1, east, 2)])
        with db:
            # A declared value equality may also install an immediate FK.
            if partial_key:
                db.execute("PRAGMA defer_foreign_keys = ON")
            db.executemany(assign, [(west, 1, east, 1), (east, 1, west, 1), (east, 2, east, 2)])
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(assign, (None, None, east, 1))
        with db:
            db.execute(f'UPDATE Node SET {target["@set"]}=NULL, {target["Id"]}=NULL WHERE Id=1')
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("action", ["Cascade", "SetNull"])
def test_inferred_self_partner_delete_updates_the_peer(indexed: bool, action: str) -> None:
    """A symmetric link supports delete actions from either endpoint."""
    model = document(f"""<EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Peer" Type="C.Node" Partner="Peer"><OnDelete Action="{action}"/>
        <Annotation Term="Semantics.RelationshipId" String="Pair"/>
      </NavigationProperty></EntityType>""")
    index = companion()
    rel = index["relationships"][0]
    for end in rel["ends"]:
        end["type"] = "Catalog.Node"
    rel["constraints"] = []
    sql, report = compile_model(model, model.relationships(index if indexed else None))
    (mapping,) = report["relationships"]
    assert mapping["on_delete"] == mapping["on_dependent_delete"] == action
    ((foreign_key, _),) = mapping["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            db.execute(f"INSERT INTO Node (Id,{q(foreign_key)}) VALUES (1,2),(2,1),(3,NULL)")
        with db:
            db.execute("DELETE FROM Node WHERE Id=1")
        expected = [(3, None)] if action == "Cascade" else [(2, None), (3, None)]
        assert (
            db.execute(f"SELECT Id,{q(foreign_key)} FROM Node ORDER BY Id").fetchall() == expected
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_companion_pair_order_preserves_the_composite_key_mapping() -> None:
    """Validate each column pair and emit the CSDL order regardless of index ordering."""
    model = document("""<EntityType Name="A"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="BX" Type="Edm.Int32"/><Property Name="BY" Type="Edm.Int32"/>
      <NavigationProperty Name="Peer" Type="C.B">
        <ReferentialConstraint Property="BX" ReferencedProperty="X"/>
        <ReferentialConstraint Property="BY" ReferencedProperty="Y"/>
        <Annotation Term="Semantics.RelationshipId" String="Pair"/>
      </NavigationProperty></EntityType>
      <EntityType Name="B"><Key><PropertyRef Name="X"/><PropertyRef Name="Y"/></Key>
        <Property Name="X" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Y" Type="Edm.Int32" Nullable="false"/></EntityType>""")
    index = companion()
    rel = index["relationships"][0]
    rel["ends"][0]["multiplicity"] = "*"
    rel["constraints"] = [
        {"dependent": "BY", "principal": "Y"},
        {"dependent": "BX", "principal": "X"},
    ]
    sql, report = compile_model(model, model.relationships(index))
    assert report["relationships"][0]["sql_columns"] == [("BX", "X"), ("BY", "Y")]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO B VALUES (1,2)")
        db.execute("INSERT INTO A VALUES (7,1,2)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE A SET BX=2, BY=1")
    rel["constraints"][0] = rel["constraints"][1]
    with pytest.raises(ValueError, match="companion fields disagree"):
        model.relationships(index)


def test_required_self_partner_can_share_part_of_a_composite_identity() -> None:
    """A tenant key used on both sides needs one equality in the reciprocal foreign key."""
    model = document(
        """<EntityType Name="Node"><Key><PropertyRef Name="Tenant"/><PropertyRef Name="Id"/></Key>
      <Property Name="Tenant" Type="Edm.Int32" Nullable="false"/><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
      <Property Name="PeerId" Type="Edm.Int32" Nullable="false"/>
      <NavigationProperty Name="Peer" Type="C.Node" Nullable="false" Partner="Peer">
        <ReferentialConstraint Property="Tenant" ReferencedProperty="Tenant"/>
        <ReferentialConstraint Property="PeerId" ReferencedProperty="Id"/>
      </NavigationProperty></EntityType>"""
    )
    sql, report = compile_model(model, model.relationships())
    (mapping,) = report["relationships"]
    assert mapping["inverse_sql_columns"].count(("Tenant", "Tenant")) == 1
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with db:
            db.execute("INSERT INTO Node VALUES (1,7,8),(1,8,7),(2,7,7)")
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("INSERT INTO Node VALUES (3,1,2),(3,2,3),(3,3,1)")
        assert db.execute("SELECT count(*) FROM Node").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
