"""Load singleton resources using the foreign keys published in the mapping report."""

import sqlite3
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q

METADATA = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
  <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop" Alias="S">
    <EntityType Name="Product"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Decimal" Scale="2" Nullable="false" DefaultValue="9.00"/>
      <Property Name="Label" Type="Edm.String"/></EntityType>
    <EntityType Name="Book" BaseType="S.Product"><Property Name="Author" Type="Edm.String"/></EntityType>
    <EntityContainer Name="Catalog"><EntitySet Name="Shop" EntityType="S.Product"/>
      <EntitySet Name="Outlet" EntityType="S.Product"/>
      <Singleton Name="Featured" Type="S.Product"/>
      <Singleton Name="Pick" Type="S.Book" Nullable="true"/></EntityContainer>
    <EntityContainer Name="Library" Extends="S.Catalog"><Singleton Name="Featured" Type="S.Book"/></EntityContainer>
  </Schema></DataServices></Edmx>"""


def compile_recipe(metadata: str = METADATA) -> tuple[str, MappingReport]:
    model = Model(metadata)
    return compile_model(model, model.relationships())


def test_two_singletons_can_select_the_same_entity_without_duplicating_it() -> None:
    sql, report = compile_recipe()
    catalog = report["entity_containers"]["Shop.Catalog"]["resources"]
    library = report["entity_containers"]["Shop.Library"]["resources"]
    assert catalog["Pick"] == library["Pick"]
    assert catalog["Featured"]["nullable"] is False
    featured = catalog["Featured"]["singleton_binding"]
    override = library["Featured"]["singleton_binding"]
    pick = catalog["Pick"]["singleton_binding"]
    assert len({featured["table"], override["table"], pick["table"]}) == 3
    assert [parent for _, parent in pick["key_columns"]] == ["@set", "Id"]
    scope, key = (q(child) for child, _ in pick["key_columns"])
    shop, outlet = (catalog[s]["origin"] for s in ("Shop", "Outlet"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            'INSERT INTO Product(Id,Label,"@set") VALUES (?,?,?)',
            [("1", "first", shop), ("1", "second", outlet), ("2", "third", shop)],
        )
        db.execute('INSERT INTO Book(Id,Author,"@set") VALUES (?,?,?)', ("1", "writer", outlet))
        for binding in (featured, override, pick):
            table = q(binding["table"])
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
            db.execute(f"INSERT INTO {table}({scope},{key}) VALUES (?,?)", (outlet, "1"))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"INSERT INTO {table}({scope},{key}) VALUES (?,?)", (outlet, "1"))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"UPDATE {table} SET {q(binding['slot_column'])}=2")
        # The base declaration can select an ordinary product. The override requires a book.
        db.execute(f"UPDATE {q(featured['table'])} SET {scope}=?", (shop,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE {q(override['table'])} SET {scope}=?", (shop,))
        table = q(pick["table"])
        for assignment in (f"{scope}=NULL", f"{key}=NULL", f"{key}='1.00'"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"UPDATE {table} SET {assignment}")
        db.execute(f"UPDATE {table} SET {scope}=NULL,{key}=NULL")
        assert db.execute(f"SELECT {scope},{key} FROM {table}").fetchone() == (None, None)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE {q(featured['table'])} SET {scope}=NULL,{key}=NULL")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('DELETE FROM Book WHERE Id=? AND "@set"=?', ("1", outlet))
        assert db.execute("SELECT count(*) FROM Product").fetchone() == (3,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("with_set", [False, True])
def test_singleton_can_share_a_set_row_or_address_a_different_entity_with_the_same_key(
    with_set: bool,
) -> None:
    resource = (
        '<EntitySet Name="Other" EntityType="S.Product"/>'
        if with_set
        else '<Singleton Name="Other" Type="S.Product"/>'
    )
    start = METADATA.index("<EntityContainer")
    end = METADATA.rindex("</EntityContainer>") + len("</EntityContainer>")
    xml = METADATA[:start] + f"""<EntityContainer Name="Catalog">{resource}
        <Singleton Name="Pick" Type="S.Product"/></EntityContainer>""" + METADATA[end:]
    sql, report = compile_recipe(xml)
    resources = report["entity_containers"]["Shop.Catalog"]["resources"]
    other, pick = (resources[name]["declaration"] for name in ("Other", "Pick"))
    assert report["singleton_key_scopes"] == {"Shop.Product": [other, pick]}
    selection = q(resources["Pick"]["singleton_binding"]["table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            "INSERT INTO Product(\"@set\",Id,Label) VALUES (?,'1',?)",
            [(other, "pear"), (pick, "apple")],
        )
        if not with_set:
            other_table = q(resources["Other"]["singleton_binding"]["table"])
            db.execute(
                f"""INSERT INTO {other_table}("target_@set",target_Id) VALUES (?,'1')""", (other,)
            )
        db.execute(f"""INSERT INTO {selection}("target_@set",target_Id) VALUES (?,'1')""", (pick,))
        query = (
            f'SELECT Label FROM Product JOIN {selection} ON "@set"="target_@set" AND Id=target_Id'
        )
        assert db.execute(query).fetchone() == ("apple",)
        db.execute(f'UPDATE {selection} SET "target_@set"=?', (other,))
        assert db.execute(query).fetchone() == ("pear",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unscoped_singleton_records_an_explicit_null_and_supports_deferred_import() -> None:
    start, end = METADATA.index("<EntityContainer"), METADATA.rindex("</EntityContainer>") + len(
        "</EntityContainer>"
    )
    xml = (
        METADATA[:start]
        + """<EntityContainer Name="Catalog"><Singleton Name="Pick" Type="S.Book" Nullable="true"/>
        </EntityContainer>"""
        + METADATA[end:]
    )
    sql, report = compile_recipe(xml)
    resources = report["entity_containers"]["Shop.Catalog"]["resources"]
    pick = q(resources["Pick"]["singleton_binding"]["table"])
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(f"INSERT INTO {pick} DEFAULT VALUES")
        assert db.execute(f"SELECT target_Id FROM {pick}").fetchone() == (None,)
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute(f"UPDATE {pick} SET target_Id='5'")
        db.execute("INSERT INTO Product(Id) VALUES ('5')")
        db.execute("INSERT INTO Book(Id) VALUES ('5')")
        db.commit()
        assert db.execute(f"SELECT target_Id FROM {pick}").fetchone() == ("5",)


@pytest.mark.parametrize(
    ("version", "nullable", "message"),
    [
        ("4.0", "true", "requires OData 4.01"),
        ("4.0", "false", "requires OData 4.01"),
        ("4.01", "yes", "invalid singleton Nullable"),
    ],
)
def test_invalid_nullable_singleton_declarations(version: str, nullable: str, message: str) -> None:
    xml = METADATA.replace('Version="4.01"', f'Version="{version}"').replace(
        'Name="Pick" Type="S.Book" Nullable="true"',
        f'Name="Pick" Type="S.Book" Nullable="{nullable}"',
    )
    with pytest.raises(ValueError, match=message):
        compile_recipe(xml)
