"""Follow a subtype's inverse navigation without excluding other valid base-type targets."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html
from odatasql.sqlite.render.property_mapping import PropertyMappings
from odatasql.sqlite.storage.columns import q

TAG = '<Annotation Term="Semantics.RelationshipId" String="Assignment"/>'


def catalog(
    *,
    reverse: bool = False,
    many: bool = False,
    constrained: bool = False,
    subtype_navigation: str = 'Type="Collection(F.Task)"',
    rule: str = "",
    team_partner: str = 'Partner="Owners"',
    task_partner: str = "",
    owner_default: str = "",
    owner_action: str = "",
) -> Model:
    """Declare Team.Tasks on a subtype and the inverse Task.Owners against Account."""
    account = """<EntityType Name="Account"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>"""
    team = f"""<EntityType Name="Team" BaseType="F.Account">
        <NavigationProperty Name="Tasks" {subtype_navigation} {team_partner}>
        {rule}{TAG}</NavigationProperty></EntityType>"""
    target = "Collection(F.Account)" if many else "F.Account"
    constraint = (
        '<ReferentialConstraint Property="OwnerId" ReferencedProperty="Id"/>' if constrained else ""
    )
    task = f"""<EntityType Name="Task"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="OwnerId" Type="Edm.Int32" {owner_default}/>
        <NavigationProperty Name="Owners" Type="{target}" {task_partner}>{constraint}{owner_action}{TAG}</NavigationProperty>
        </EntityType>"""
    declarations = [account, team, '<EntityType Name="Personal" BaseType="F.Account"/>', task]
    if reverse:
        declarations.reverse()
    return Model(f"""<Edmx Version="4.01" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema Namespace="Fleet" Alias="F" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        {''.join(declarations)}<EntityContainer Name="Api">
        <EntitySet Name="East" EntityType="F.Account"/><EntitySet Name="West" EntityType="F.Account"/>
        </EntityContainer></Schema></DataServices></Edmx>""")


def companion(many: bool, constrained: bool, reverse: bool) -> dict:
    """Describe both physical ends independently of the subtype that declares Tasks."""
    ends = [
        {"role": "account", "type": "F.Account", "multiplicity": "*" if many else "0..1"},
        {"role": "task", "type": "F.Task", "multiplicity": "*"},
    ]
    return {
        "relationships": [
            {
                "id": "Assignment",
                "ends": ends[::-1] if reverse else ends,
                "constraints": [{"dependent": "OwnerId", "principal": "Id"}] if constrained else [],
                **({"principal": "account", "dependent": "task"} if constrained else {}),
            }
        ]
    }


@pytest.mark.parametrize("mode", ["metadata", "index", "reversed index"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("many", "constrained"), [(False, False), (False, True), (True, False)])
def test_subtype_inverse_reaches_only_its_rows_while_the_partner_accepts_all_accounts(
    mode: str, reverse: bool, many: bool, constrained: bool
) -> None:
    model = catalog(reverse=reverse, many=many, constrained=constrained)
    index = None if mode == "metadata" else companion(many, constrained, mode == "reversed index")
    sql, mapping = compile_model(model, model.relationships(index))
    (relation,) = mapping["relationships"]
    joins = relation["navigation_source_joins"]
    assert joins == {
        "Fleet.Team.Tasks": [
            {
                "table": "Team",
                "parent_table": "Account",
                "columns": [("@set", "@set"), ("Id", "Id")],
            }
        ]
    }
    east, west = "Fleet.Api/East", "Fleet.Api/West"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany('INSERT INTO Account ("@set", Id) VALUES (?, 7)', [(east,), (west,)])
        db.execute('INSERT INTO Account ("@set", Id) VALUES (?, 8)', (west,))
        db.execute('INSERT INTO Team ("@set", Id) VALUES (?, 7)', (east,))
        db.execute('INSERT INTO Personal ("@set", Id) VALUES (?, 7)', (west,))
        links = [(1, east, 7), (2, west, 7), (3, west, 8)]
        if many:
            roles = relation["navigation_sources"]
            account_cols = dict(
                (dest, src) for src, dest in relation["link_columns"][roles["Fleet.Team.Tasks"]]
            )
            task_column, _ = relation["link_columns"][roles["Fleet.Task.Owners"]][0]
            source = q(relation["link_table"])
            db.executemany("INSERT INTO Task (Id) VALUES (?)", [(1,), (2,), (3,)])
            links.append((2, east, 7))
        else:
            assert relation["principal"] == "Fleet.Account"
            account_cols = {dest: src for src, dest in relation["sql_columns"]}
            if constrained:
                assert account_cols["Id"] == "OwnerId"
            task_column, source = "Id", "Task"
        fields = ", ".join(map(q, [task_column, account_cols["@set"], account_cols["Id"]]))
        db.executemany(f"INSERT INTO {source} ({fields}) VALUES (?,?,?)", links)
        match = " AND ".join(f"s.{q(col)} = t.{q(key)}" for key, col in account_cols.items())
        tasks = db.execute(
            f"SELECT s.{q(task_column)} FROM {source} s JOIN Team t ON {match} ORDER BY 1"
        ).fetchall()
        assert tasks == ([(1,), (2,)] if many else [(1,)])
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.row_factory = sqlite3.Row
        assert "Join Team to Account on the listed key columns." in schema_html(db, model, mapping)
    groups = dict(PropertyMappings(model, mapping).groups())
    team_row = next(row for row in groups["Fleet.Team"] if row.source == "Tasks")
    assert {("Team", "@set"), ("Team", "Id"), ("Account", "@set"), ("Account", "Id")} <= set(
        team_row.targets
    )
    owner_row = next(row for row in groups["Fleet.Task"] if row.source == "Owners")
    assert all(table != "Team" for table, _ in owner_row.targets)


def test_companion_cannot_narrow_the_target_of_a_base_typed_navigation() -> None:
    index = companion(False, False, False)
    index["relationships"][0]["ends"][0]["type"] = "F.Team"
    with pytest.raises(ValueError, match="companion end types"):
        catalog().relationships(index)


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("team_partner", ["", 'Partner="Owners"'])
def test_cast_path_and_optional_reciprocal_declaration_select_one_relationship(
    team_partner: str, indexed: bool
) -> None:
    model = catalog(team_partner=team_partner, task_partner='Partner="F.Team/Tasks"')
    sql, mapping = compile_model(
        model, model.relationships(companion(False, False, False) if indexed else None)
    )
    (relation,) = mapping["relationships"]
    assert relation["navigation_sources"] == {
        "Fleet.Team.Tasks": "principal",
        "Fleet.Task.Owners": "dependent",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert {row[2] for row in db.execute("PRAGMA foreign_key_list(Task)")} == {"Account"}


@pytest.mark.parametrize(
    ("subtype_navigation", "rule", "message"),
    [
        (
            'Type="F.Task"',
            '<ReferentialConstraint Property="Id" ReferencedProperty="Id"/>',
            "field constraints",
        ),
        ('Type="Collection(F.Task)" ContainsTarget="true"', "", "containment"),
    ],
)
@pytest.mark.parametrize("indexed", [False, True])
def test_subtype_only_constraints_are_never_installed_on_the_whole_base_table(
    subtype_navigation: str, rule: str, message: str, indexed: bool
) -> None:
    model = catalog(subtype_navigation=subtype_navigation, rule=rule)
    with pytest.raises(ValueError, match=message):
        model.relationships(companion(False, False, False) if indexed else None)


def test_cast_loads_a_referenced_subtype_and_uses_its_documents_aliases() -> None:
    entry = """<e:Edmx xmlns:e="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
        <e:Reference Uri="types.xml"><e:Include Namespace="Domain" Alias="D"/></e:Reference>
        <e:DataServices><Schema Namespace="Service" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Task"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Owner" Type="D.Account" Partner="D.Team/Tasks"/></EntityType>
        </Schema></e:DataServices></e:Edmx>"""
    dependency = """<e:Edmx xmlns:e="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
        <e:Reference Uri="main.xml"><e:Include Namespace="Service" Alias="D"/></e:Reference>
        <e:DataServices><Schema Namespace="Domain" Alias="Local" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Account"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Division" BaseType="Local.Account"/>
        <EntityType Name="Team" BaseType="Local.Division">
        <NavigationProperty Name="Tasks" Type="Collection(D.Task)" Partner="Owner"/></EntityType>
        </Schema></e:DataServices></e:Edmx>"""
    model = Model(entry, metadata_uri="main.xml", references={"types.xml": dependency})
    _, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    assert rel["navigation_source_joins"]["Domain.Team.Tasks"] == [
        {"table": "Division", "parent_table": "Account", "columns": [("Id", "Id")]},
        {"table": "Team", "parent_table": "Division", "columns": [("Id", "Id")]},
    ]


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("action", ["SetNull", "Cascade"])
def test_subtype_join_switches_from_local_identity_to_the_declared_key(
    scalar: bool, action: str
) -> None:
    inverse_type = "D.Task" if scalar else "Collection(D.Task)"
    model = Model(
        f"""<Edmx Version="4.01" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema Namespace="Directory" Alias="D" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Account"/>
        <EntityType Name="Registered" BaseType="D.Account"><Key><PropertyRef Name="Code"/></Key>
        <Property Name="Code" Type="Edm.String" Nullable="false"/></EntityType>
        <EntityType Name="Team" BaseType="D.Registered">
        <NavigationProperty Name="Tasks" Type="{inverse_type}" Partner="Owner"><OnDelete Action="{action}"/></NavigationProperty></EntityType>
        <EntityType Name="Task"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Owner" Type="D.Account"/></EntityType></Schema></DataServices></Edmx>"""
    )
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    assert rel["navigation_source_joins"]["Directory.Team.Tasks"] == [
        {"table": "Registered", "parent_table": "Account", "columns": [("@id", "@id")]},
        {"table": "Team", "parent_table": "Registered", "columns": [("Code", "Code")]},
    ]
    ((owner_id, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Account ("@id") VALUES (1),(2)')
        db.execute('INSERT INTO Registered ("@id",Code) VALUES (2,?)', ("central",))
        db.execute("INSERT INTO Team (Code) VALUES ('central')")
        db.execute(f"INSERT INTO Task (Id, {q(owner_id)}) VALUES (100,1),(101,2)")
        assert db.execute(f"""
            SELECT task.Id FROM Team
            JOIN Registered USING (Code)
            JOIN Account ON Registered."@id" = Account."@id"
            JOIN Task ON Task.{q(owner_id)} = Account."@id"
        """).fetchall() == [(101,)]
        if scalar:
            db.execute(f"INSERT INTO Task (Id, {q(owner_id)}) VALUES (102,1)")
            db.commit()
            db.execute('UPDATE Registered SET "@id"=1 WHERE Code=?', ("central",))
            with pytest.raises(sqlite3.IntegrityError):
                db.commit()
            db.rollback()
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute("UPDATE Team SET Code='new'")
            db.execute("UPDATE Registered SET Code='new' WHERE Code='central'")
            db.commit()
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []

        db.execute("DELETE FROM Registered")
        db.commit()
        expected = None if action == "Cascade" else (None,)
        assert db.execute(f"SELECT {q(owner_id)} FROM Task WHERE Id=101").fetchone() == expected
        assert db.execute(f"SELECT {q(owner_id)} FROM Task WHERE Id=100").fetchone() == ("1",)


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize(("many", "declared"), [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("required", [False, True])
def test_scalar_partner_is_checked_at_commit_only_for_the_declaring_subtype(
    indexed: bool, many: bool, declared: bool, required: bool
) -> None:
    type_attribute = 'Type="F.Task"' + (' Nullable="false"' if required else "")
    model = catalog(many=many, constrained=declared, subtype_navigation=type_attribute)
    index = companion(many, declared, reverse=True) if indexed else None
    sql, report = compile_model(model, model.relationships(index))
    (rel,) = report["relationships"]
    rule = rel["subtype_cardinality"]["Fleet.Team.Tasks"]
    assert rule["multiplicity"] == ("1" if required else "0..1")
    west, east = "Fleet.Api/West", "Fleet.Api/East"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("PRAGMA recursive_triggers").fetchone() == (1,)
        if many:
            role = rel["navigation_sources"]["Fleet.Team.Tasks"]
            columns = {target: field for field, target in rel["link_columns"][role]}
            ((task_id, _),) = rel["link_columns"][rel["navigation_sources"]["Fleet.Task.Owners"]]
            edge = q(rel["link_table"])
            db.executemany("INSERT INTO Task(Id) VALUES (?)", [(1,), (2,), (3,)])
        else:
            edge, task_id = "Task", "Id"
            columns = {target: field for field, target in rel["sql_columns"]}
        fields = ", ".join(map(q, [task_id, columns["@set"], columns["Id"]]))
        attach = f"INSERT INTO {edge} ({fields}) VALUES (?,?,7)"
        move = f"UPDATE {edge} SET {q(columns['@set'])}=? WHERE {q(task_id)}=?"
        add_team = 'INSERT INTO Team ("@set",Id) VALUES (?,7)'
        db.executemany('INSERT INTO Account ("@set",Id) VALUES (?,7)', [(west,), (east,)])
        db.execute(add_team, (east,))
        db.executemany(attach, [(1, west), (2, west), (3, east)])
        db.commit()

        # A preexisting base row with two assignments cannot become a team.
        db.execute(add_team, (west,))
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.rollback()

        # A second edge, including a move between same-key accounts, is also checked.
        db.execute(move, (east, 1))
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        # Repair a temporary violation without reloading either subtype or link.
        db.execute(move, (west, 3))
        db.commit()
        db.execute(f"DELETE FROM {edge} WHERE {q(task_id)} = 1")
        if required:
            with pytest.raises(sqlite3.IntegrityError):
                db.commit()
            db.rollback()
        else:
            db.commit()
        # Multiple links remain legal for a sibling with the same OData key.
        db.execute('INSERT INTO Personal ("@set",Id) VALUES (?,7)', (west,))
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_required_inverse_checks_a_replaced_edge_and_rejects_forged_proof() -> None:
    model = catalog(subtype_navigation='Type="F.Task" Nullable="false"')
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    rule = rel["subtype_cardinality"]["Fleet.Team.Tasks"]
    cols = {target: source for source, target in rel["sql_columns"]}
    put = f'INSERT OR REPLACE INTO Task (Id,{q(cols["@set"])},{q(cols["Id"])}) VALUES (?,?,7)'
    west, east = "Fleet.Api/West", "Fleet.Api/East"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany('INSERT INTO Account ("@set",Id) VALUES (?,7)', [(east,), (west,)])
        db.execute(put, (3, east))
        db.execute('INSERT INTO Team ("@set",Id) VALUES (?,7)', (east,))
        db.commit()
        assert report["summary"]["subtype_cardinality_tables"] == 1
        assert report["summary"]["association_tables"] == 0
        db.execute(put, (3, west))
        with pytest.raises(sqlite3.IntegrityError, match="Invalid cardinality"):
            db.execute(f'INSERT OR REPLACE INTO {q(rule["table"])} VALUES (?,7)', (east,))
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.rollback()
        db.execute('INSERT INTO Team ("@set",Id) VALUES (?,7)', (west,))
        with pytest.raises(sqlite3.IntegrityError, match="Invalid cardinality"):
            db.execute(f'UPDATE {q(rule["table"])} SET {q(rule["columns"][0])}=?', (west,))
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute(put, (4, west))
        db.commit()
        db.execute(f'DELETE FROM {q(rule["table"])}')
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.rollback()
        db.execute('DELETE FROM Team WHERE "@set"=?', (east,))
        db.execute(put, (4, east))
        db.execute('DELETE FROM Team WHERE "@set"=?', (west,))
        db.commit()
        assert db.execute(f'SELECT * FROM {q(rule["table"])}').fetchall() == []


@pytest.mark.parametrize("indexed", [False, True])
def test_scalar_inverse_with_both_relationship_roles_in_the_same_hierarchy(indexed: bool) -> None:
    model = Model(f"""<Edmx Version="4.01" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema Namespace="Org" Alias="D" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Sponsor" Type="D.Person">{TAG}</NavigationProperty></EntityType>
        <EntityType Name="Fellow" BaseType="D.Person">
        <NavigationProperty Name="Protege" Type="D.Person" Partner="Sponsor">{TAG}</NavigationProperty></EntityType>
        </Schema></DataServices></Edmx>""")
    index = {
        "relationships": [
            {
                "id": "Assignment",
                "constraints": [],
                "ends": [
                    {"role": "mentor", "type": "D.Person", "multiplicity": "0..1"},
                    {"role": "learner", "type": "D.Person", "multiplicity": "*"},
                ],
            }
        ]
    }
    sql, report = compile_model(model, model.relationships(index if indexed else None))
    (rel,) = report["relationships"]
    ((sponsor, _),) = rel["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany("INSERT INTO Person (Id) VALUES (?)", [(1,), (2,), (3,), (4,)])
        db.execute("INSERT INTO Fellow (Id) VALUES (1)")
        db.execute(f"UPDATE Person SET {q(sponsor)}=2 WHERE Id IN (3,4)")
        db.commit()
        db.execute(f"UPDATE Person SET {q(sponsor)}=1 WHERE Id IN (3,4)")
        with pytest.raises(sqlite3.IntegrityError):
            db.commit()
        db.execute(f"UPDATE Person SET {q(sponsor)}=NULL WHERE Id=4")
        db.commit()
        db.row_factory = sqlite3.Row
        html = schema_html(db, model, report)
        assert "SQLite checks for at most one related row at commit" in html
        assert rel["subtype_cardinality"]["Org.Fellow.Protege"]["table"] in html


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("deleted", ["Account", "Team"])
@pytest.mark.parametrize("action", ["None", "SetNull", "SetDefault", "Cascade"])
@pytest.mark.parametrize(("many", "declared"), [(True, False), (False, True), (False, False)])
def test_delete_action_is_local_to_the_declaring_subtype(
    indexed: bool, deleted: str, action: str, many: bool, declared: bool
) -> None:
    model = catalog(
        many=many,
        constrained=declared,
        rule=f'<OnDelete Action="{action}"/>',
        owner_default='DefaultValue="8"',
    )
    index = companion(many, declared, reverse=True) if indexed else None
    sql, report = compile_model(model, model.relationships(index))
    (rel,) = report["relationships"]
    assert rel["subtype_delete_actions"] == {"Fleet.Team.Tasks": action}
    assert "on_delete" not in rel and "link_delete_actions" not in rel
    east, west = "Fleet.Api/East", "Fleet.Api/West"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            'INSERT INTO Account ("@set",Id) VALUES (?,?)', [(east, 7), (west, 7), (east, 8)]
        )
        db.execute('INSERT INTO Team ("@set",Id) VALUES (?,7)', (east,))
        db.execute('INSERT INTO Personal ("@set",Id) VALUES (?,7)', (west,))
        if many:
            role = rel["navigation_sources"]["Fleet.Team.Tasks"]
            columns = {target: field for field, target in rel["link_columns"][role]}
            ((task_id, _),) = rel["link_columns"][rel["navigation_sources"]["Fleet.Task.Owners"]]
            edge = q(rel["link_table"])
            db.execute("INSERT INTO Task (Id) VALUES (1),(2)")
        else:
            edge, task_id = "Task", "Id"
            columns = {target: field for field, target in rel["sql_columns"]}
        fields = ", ".join(map(q, [task_id, columns["@set"], columns["Id"]]))
        db.executemany(f"INSERT INTO {edge} ({fields}) VALUES (?,?,7)", [(1, east), (2, west)])
        db.commit()
        db.execute('DELETE FROM Personal WHERE "@set"=?', (west,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('DELETE FROM Account WHERE "@set"=? AND Id=7', (west,))
        delete = f'DELETE FROM {deleted} WHERE "@set"=? AND Id=7'
        if action == "None":
            with pytest.raises(sqlite3.IntegrityError, match="Fleet.Team.Tasks"):
                db.execute(delete, (east,))
            db.execute(f"DELETE FROM {edge} WHERE {q(task_id)}=1")
        db.execute(delete, (east,))
        rows = db.execute(f"SELECT {fields} FROM {edge} ORDER BY 1").fetchall()
        expected: list[tuple[int, str | None, int | None]] = []
        if not many and action in ("SetNull", "SetDefault"):
            replacement = (1, east, 8) if action == "SetDefault" and declared else (1, None, None)
            expected.append(replacement)
        expected.append((2, west, 7))
        assert rows == expected
        if action == "Cascade":
            assert db.execute("SELECT Id FROM Task ORDER BY Id").fetchall() == [(2,)]
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        db.row_factory = sqlite3.Row
        assert f"Deleting a Fleet.Team applies OnDelete={action}" in schema_html(db, model, report)


def test_subtype_restriction_checks_live_targets_during_an_inverse_cascade() -> None:
    model = catalog(
        many=True,
        rule='<OnDelete Action="None"/>',
        owner_action='<OnDelete Action="Cascade"/>',
    )
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    roles = relation["navigation_sources"]
    owners = {target: col for col, target in relation["link_columns"][roles["Fleet.Team.Tasks"]]}
    ((task, _),) = relation["link_columns"][roles["Fleet.Task.Owners"]]
    bridge = q(relation["link_table"])
    fields = ", ".join(map(q, [task, owners["@set"], owners["Id"]]))
    east = "Fleet.Api/East"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Account ("@set",Id) VALUES (?,7)', (east,))
        db.execute('INSERT INTO Team ("@set",Id) VALUES (?,7)', (east,))
        db.execute("INSERT INTO Task (Id) VALUES (1),(2)")
        db.executemany(f"INSERT INTO {bridge} ({fields}) VALUES (?,?,7)", [(1, east), (2, east)])
        db.commit()
        with pytest.raises(sqlite3.IntegrityError, match="Fleet.Team.Tasks"):
            db.execute("DELETE FROM Task WHERE Id=1")
        assert db.execute("SELECT count(*) FROM Task").fetchone() == (2,)
        db.execute(f"DELETE FROM {bridge} WHERE {q(task)}=2")
        db.execute("DELETE FROM Task WHERE Id=1")
        db.commit()
        assert db.execute("SELECT Id FROM Task").fetchall() == [(2,)]
        assert db.execute("SELECT Id FROM Account").fetchall() == []
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_subtype_reset_exempts_only_the_dependent_that_dies_with_its_ancestor() -> None:
    model = Model("""<Edmx Version="4.01" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema Namespace="Org" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Person"/>
        <EntityType Name="Member" BaseType="Org.Person"><Key><PropertyRef Name="Code"/></Key>
        <Property Name="Code" Type="Edm.String" Nullable="false"/></EntityType>
        <EntityType Name="Fellow" BaseType="Org.Member">
        <NavigationProperty Name="Sponsor" Type="Org.Person" Nullable="false"/>
        <NavigationProperty Name="Proteges" Type="Collection(Org.Fellow)" Partner="Sponsor">
        <OnDelete Action="SetNull"/></NavigationProperty></EntityType>
        </Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    (relation,) = report["relationships"]
    ((sponsor, _),) = relation["sql_columns"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Person ("@id") VALUES (1),(2)')
        db.execute("""INSERT INTO Member ("@id",Code) VALUES (1,'A'),(2,'B')""")
        db.execute(f"""INSERT INTO Fellow (Code,{q(sponsor)}) VALUES ('A',1),('B',1)""")
        db.commit()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('DELETE FROM Person WHERE "@id"=1')
        db.execute(f"UPDATE Fellow SET {q(sponsor)}=2 WHERE Code='B'")
        db.execute('DELETE FROM Person WHERE "@id"=1')
        db.commit()
        assert db.execute("SELECT Code FROM Fellow").fetchall() == [("B",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("inverse", ["None", "Cascade"])
def test_subtype_cascade_honors_the_inverse_on_a_shared_task(inverse: str) -> None:
    model = catalog(
        many=True,
        rule='<OnDelete Action="Cascade"/>',
        owner_action=f'<OnDelete Action="{inverse}"/>',
    )
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    roles = rel["navigation_sources"]
    owner = {parent: child for child, parent in rel["link_columns"][roles["Fleet.Team.Tasks"]]}
    ((task, _),) = rel["link_columns"][roles["Fleet.Task.Owners"]]
    fields = ", ".join(map(q, [task, owner["@set"], owner["Id"]]))
    bridge = q(rel["link_table"])
    east, west = "Fleet.Api/East", "Fleet.Api/West"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany('INSERT INTO Account ("@set",Id) VALUES (?,7)', [(east,), (west,)])
        db.executemany('INSERT INTO Team ("@set",Id) VALUES (?,7)', [(east,), (west,)])
        db.execute("INSERT INTO Task (Id) VALUES (1),(2)")
        db.executemany(
            f"INSERT INTO {bridge} ({fields}) VALUES (?,?,7)", [(1, east), (1, west), (2, west)]
        )
        db.commit()
        delete = 'DELETE FROM Account WHERE "@set"=?'
        if inverse == "None":
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(delete, (east,))
            assert db.execute("SELECT count(*) FROM Account").fetchone() == (2,)
            assert db.execute(f"SELECT count(*) FROM {bridge}").fetchone() == (3,)
            db.execute(f"DELETE FROM {bridge} WHERE {q(task)}=1 AND {q(owner['@set'])}=?", (west,))
        db.execute(delete, (east,))
        db.commit()
        assert db.execute("SELECT Id FROM Task").fetchall() == ([(2,)] if inverse == "None" else [])
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_subtype_cascade_deletes_a_keyless_root_through_a_derived_targets_bridge_key() -> None:
    model = Model("""<Edmx Version="4.01" xmlns="http://docs.oasis-open.org/odata/ns/edmx">
        <DataServices><Schema Namespace="Org" xmlns="http://docs.oasis-open.org/odata/ns/edm">
        <EntityType Name="Account"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/></EntityType>
        <EntityType Name="Team" BaseType="Org.Account">
        <NavigationProperty Name="Tasks" Type="Collection(Org.Task)" Partner="Owners">
        <OnDelete Action="Cascade"/></NavigationProperty></EntityType>
        <EntityType Name="Record" Abstract="true"/>
        <EntityType Name="Item" BaseType="Org.Record"><Key><PropertyRef Name="Code"/></Key>
        <Property Name="Code" Type="Edm.String" Nullable="false"/></EntityType>
        <EntityType Name="Task" BaseType="Org.Item">
        <NavigationProperty Name="Owners" Type="Collection(Org.Account)"/></EntityType>
        </Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    roles = rel["navigation_sources"]
    ((owner, _),) = rel["link_columns"][roles["Org.Team.Tasks"]]
    ((task, _),) = rel["link_columns"][roles["Org.Task.Owners"]]
    bridge = q(rel["link_table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Account (Id) VALUES (1),(2)")
        db.execute("INSERT INTO Team (Id) VALUES (1)")
        db.execute("""INSERT INTO Record ("@id") VALUES ('r1'),('r2')""")
        db.execute("""INSERT INTO Item (Code,"@id") VALUES ('A','r1'),('B','r2')""")
        db.execute("INSERT INTO Task (Code) VALUES ('A'),('B')")
        db.execute(f"INSERT INTO {bridge} ({q(owner)},{q(task)}) VALUES (1,'A'),(2,'A'),(2,'B')")
        db.commit()
        db.execute("DELETE FROM Team")
        db.commit()
        assert db.execute('SELECT "@id" FROM Record').fetchall() == [("r2",)]
        assert db.execute("SELECT Code FROM Item").fetchall() == [("B",)]
        assert db.execute(f"SELECT {q(task)} FROM {bridge}").fetchall() == [("B",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
