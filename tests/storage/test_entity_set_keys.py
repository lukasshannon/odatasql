"""Load colliding OData identities and traverse their actual SQLite relationships."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
<Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Store" Alias="S">
  <EntityType Name="Batch"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    <Property Name="Name" Type="Edm.String"/>
    <NavigationProperty Name="Entries" Type="Collection(S.Entry)" Partner="Batch"><OnDelete Action="Cascade"/></NavigationProperty>
  </EntityType>
  <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="BatchId" Type="Edm.Int32"/>
    <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/>
    <NavigationProperty Name="Batch" Type="S.Batch" Partner="Entries">
      <ReferentialConstraint Property="BatchId" ReferencedProperty="Id"/>
    </NavigationProperty>
    <NavigationProperty Name="Alternates" Type="Collection(S.Entry)"/>
    <NavigationProperty Name="LastBatch" Type="S.Batch"/>
  </EntityType>
  <EntityType Name="Tracked" BaseType="S.Entry"><Property Name="Label" Type="Edm.String"/></EntityType>
  <EntityContainer Name="Api">
    <EntitySet Name="New" EntityType="S.Entry">
      <NavigationPropertyBinding Path="Batch" Target="Current"/>
      <NavigationPropertyBinding Path="Alternates" Target="Old"/>
    </EntitySet>
    <EntitySet Name="Old" EntityType="S.Entry">
      <NavigationPropertyBinding Path="Batch" Target="S.Api/History"/>
    </EntitySet>
    <EntitySet Name="Current" EntityType="S.Batch"/><EntitySet Name="History" EntityType="S.Batch"/>
  </EntityContainer>
</Schema></DataServices></Edmx>"""


@pytest.mark.parametrize("default", [None, "7"])
def test_delete_default_resolves_in_the_original_target_set(default: str | None) -> None:
    declaration = 'Name="BatchId" Type="Edm.Int32"'
    document = METADATA.replace('Action="Cascade"', 'Action="SetDefault"')
    if default is not None:
        document = document.replace(declaration, declaration + f' DefaultValue="{default}"')
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    relation = next(r for r in report["relationships"] if r["id"] == "Store.Entry.Batch")
    fk = {parent: child for child, parent in relation["sql_columns"]}
    history, current = "Store.Api/History", "Store.Api/Current"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute('INSERT INTO Batch("@set",Id) VALUES (?,1),(?,7)', (history, current))
        db.execute(
            f'INSERT INTO Entry("@set",Id,BatchId,"{fk["@set"]}") VALUES (?,3,1,?)',
            ("Store.Api/Old", history),
        )
        delete = 'DELETE FROM Batch WHERE "@set"=? AND Id=1'
        if default:
            # A row with the default ID in another set cannot satisfy the reference.
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(delete, (history,))
            db.execute('INSERT INTO Batch("@set",Id) VALUES (?,7)', (history,))
        db.execute(delete, (history,))
        result = db.execute(f'SELECT BatchId,"{fk["@set"]}" FROM Entry').fetchone()
        assert result == ((7, history) if default else (None, None))


@pytest.mark.parametrize("explicit_role", [True, False])
@pytest.mark.parametrize("target", ["Items", "Service.Items", "E.Service.Items"])
def test_legacy_association_set_selects_the_named_target_and_infers_the_unique_source(
    target: str,
    explicit_role: bool,
) -> None:
    path = Path(__file__).resolve().parents[2] / "examples/catalog-v3/metadata.edmx"
    # The set name is the default role, even for a container-qualified set.
    role_attribute = ' Role="Item"' if explicit_role else ""
    metadata = path.read_text()
    if not explicit_role:
        metadata = metadata.replace('Role="Item"', 'Role="Items"')
    document = metadata.replace(
        "</EntityContainer>",
        f"""
        <EntitySet Name="OldItems" EntityType="E.Item"/>
        <AssociationSet Name="Orders" Association="E.ItemPurchases">
          <End{role_attribute} EntitySet="{target}"/>
        </AssociationSet></EntityContainer>""",
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    relation = next(r for r in report["relationships"] if r["id"] == "Example.ItemPurchases")
    fk = {parent: child for child, parent in relation["sql_columns"]}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        current, old = "Example.Service/Items", "Example.Service/OldItems"
        db.execute('INSERT INTO Item(Id,"@set") VALUES (1,?),(1,?)', (current, old))
        insert = (
            f'INSERT INTO Purchase(Id,ItemId,"{fk["@set"]}","Example.Archive_Id") VALUES (1,1,?,1)'
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, (old,))
        db.execute(insert, (current,))


def test_set_scoped_keys_remain_distinct_through_every_storage_table() -> None:
    model = Model(METADATA)
    sql, report = compile_model(model, model.relationships())
    entities = report["entities"]
    assert entities["Store.Entry"]["key"] == ["Id"]
    scope = entities["Store.Entry"]["set_column"]
    rels = {row["id"]: row for row in report["relationships"]}
    batch = rels["Store.Entry.Batch"]
    fk = {parent: child for child, parent in batch["sql_columns"]}
    assert fk["Id"] == "BatchId"
    assert batch["set_bindings"] == {
        "dependent": {
            "Store.Api/New": ["Store.Api/Current"],
            "Store.Api/Old": ["Store.Api/History"],
        }
    }
    inferred = {parent: child for child, parent in rels["Store.Entry.LastBatch"]["sql_columns"]}
    link = rels["Store.Entry.Alternates"]
    start = link["navigation_sources"]["Store.Entry.Alternates"]
    end = "principal" if start == "dependent" else "dependent"
    link_cols = [column for role in (start, end) for column, _ in link["link_columns"][role]]
    bridge = '"' + link["link_table"] + '"'
    columns = ",".join('"' + col + '"' for col in link_cols)
    add_link = f"INSERT INTO {bridge} ({columns}) VALUES (?,?,?,?)"
    tags = report["collections"][0]
    tag_owner, tag_id = tags["owner_columns"]
    sets = report["entity_containers"]["Store.Api"]["resources"]
    new, old, current, history = [
        sets[name]["origin"] for name in ("New", "Old", "Current", "History")
    ]

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert_batch = f'INSERT INTO Batch("{scope}",Id,Name) VALUES (?,1,?)'
        db.executemany(insert_batch, [(current, "Today"), (history, "Yesterday")])
        add = f'INSERT INTO Entry("{scope}",Id,BatchId,"{fk[scope]}") VALUES (?,?,?,?)'
        db.executemany(add, [(new, 1, 1, current), (old, 1, 1, history), (new, 2, None, None)])
        for values in [
            (new, 1, 1, current),
            (current, 3, None, None),
            ("", 3, None, None),
            (new, 3, 1, history),
            (old, 3, 1, current),
            (old, 3, 1, None),
            (old, 3, None, history),
            (old, 3, 2, history),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(add, values)
        add_child = f'INSERT INTO Tracked("{scope}",Id,Label) VALUES (?,?,?)'
        db.executemany(add_child, [(new, 1, "One"), (old, 1, "Another")])
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(add_child, (old, 2, "Other set only"))
        add_tag = (
            f'INSERT INTO Entry__Tags("{tag_owner}","{tag_id}",ordinal,value) VALUES (?,1,0,?)'
        )
        db.executemany(add_tag, [(new, "First"), (old, "Second")])
        db.execute(add_link, (new, 1, old, 1))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(add_link, (new, 1, new, 1))
        update = f'UPDATE Entry SET "{inferred[scope]}"=?, "{inferred["Id"]}"=? WHERE "{scope}"=? AND Id=1'
        db.execute(update, (history, 1, old))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(update, (history, 2, old))
        db.execute(f"DELETE FROM {bridge}")
        db.execute(f'DELETE FROM Batch WHERE "{scope}"=?', (current,))
        assert db.execute("SELECT Label FROM Tracked").fetchall() == [("Another",)]
        assert db.execute("SELECT value FROM Entry__Tags").fetchall() == [("Second",)]
        joined = f'SELECT b.Name FROM Entry e JOIN Batch b ON e."{fk[scope]}"=b."{scope}" AND e.BatchId=b.Id'
        assert db.execute(joined).fetchall() == [("Yesterday",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
