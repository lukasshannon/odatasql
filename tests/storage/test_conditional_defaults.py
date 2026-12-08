"""Store omitted complex members, explicit nulls and absent parents distinctly."""

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport, SQLiteValue, apply_insert_defaults
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.render.html_view import schema_html
from odatasql.sqlite.storage.columns import q


def model_for(declarations: str) -> Model:
    return Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Example" Alias="E">
      {declarations}</Schema></DataServices></Edmx>""")


def recipe(declarations: str) -> tuple[str, MappingReport]:
    model = model_for(declarations)
    sql, report = compile_model(model, model.relationships())
    return sql, json.loads(json.dumps(report))


def insert(db: sqlite3.Connection, table: str, values: Mapping[str, SQLiteValue]) -> None:
    columns = ", ".join(map(q, values))
    parameters = ", ".join("?" for _ in values)
    db.execute(f"INSERT INTO {q(table)} ({columns}) VALUES ({parameters})", tuple(values.values()))


DECLARATIONS = """
  <ComplexType Name="Base"><Property Name="Title" Type="Edm.String" DefaultValue="it's ready"/></ComplexType>
  <ComplexType Name="Part" BaseType="E.Base">
    <Property Name="Payload" Type="Edm.Binary" DefaultValue="AP8" Nullable="false"/>
  </ComplexType>
  <ComplexType Name="Details">
    <Property Name="RequiredPart" Type="E.Part" Nullable="false"/>
    <Property Name="OptionalPart" Type="E.Part"/>
    <Property Name="Quantity" Type="Edm.Int16" DefaultValue="0"/>
  </ComplexType>
  <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
    <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
    <Property Name="Details" Type="E.Details"/>
    <Property Name="Details__present" Type="Edm.String"/>
    <Property Name="Parts" Type="Collection(E.Part)" Nullable="true"/>
  </EntityType>"""


def test_create_defaults_follow_the_nearest_present_parent() -> None:
    sql, mapping = recipe(DECLARATIONS)
    rules = mapping["conditional_defaults"]["Item"]
    outer = rules["Details__Quantity"]["presence_column"]
    assert outer != "Details__present"  # The service already declared this column.
    inner = rules["Details__OptionalPart__Title"]["presence_column"]
    required_payload = "Details__RequiredPart__Payload"
    assert rules[required_payload] == {
        "property": "Details/RequiredPart/Payload",
        "presence_column": outer,
        "value": {"hex": "00ff"},
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for values in (
            {"Id": 1},
            {"Id": 2, outer: 1},
            {
                "Id": 3,
                outer: 1,
                inner: 1,
                "Details__RequiredPart__Title": None,
                "Details__OptionalPart__Title": "",
                required_payload: b"",
            },
        ):
            original = values.copy()
            filled = apply_insert_defaults(mapping, "Item", values)
            assert values == original
            insert(db, "Item", filled)
        assert (
            db.execute(
                """SELECT Details__Quantity, Details__RequiredPart__Title, Details__RequiredPart__Payload,
                                    Details__OptionalPart__Title, Details__OptionalPart__Payload
                             FROM Item ORDER BY Id"""
            ).fetchall()
            == [
                (None, None, None, None, None),
                (0, "it's ready", b"\x00\xff", None, None),
                (0, None, b"", "", b"\x00\xff"),
            ]
        )
        for invalid in (
            {"Id": 4, outer: 1, required_payload: None},
            {"Id": 4, "Details__Quantity": 0},
            {"Id": 4, inner: 1},
        ):
            with pytest.raises(sqlite3.IntegrityError):
                insert(db, "Item", apply_insert_defaults(mapping, "Item", invalid))


def test_nullable_collection_elements_have_independent_member_defaults() -> None:
    sql, mapping = recipe(DECLARATIONS)
    table = mapping["collections"][0]["collection_table"]
    guard = mapping["conditional_defaults"][table]["value__Payload"]["presence_column"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(db, "Item", {"Id": 1})
        items: list[dict[str, SQLiteValue]] = [{}, {guard: 1}, {guard: 1, "value__Title": None}]
        for i, values in enumerate(items):
            insert(
                db,
                table,
                apply_insert_defaults(mapping, table, {"owner__Id": 1, "ordinal": i, **values}),
            )
        assert db.execute(
            f"SELECT value__Title,value__Payload FROM {q(table)} ORDER BY ordinal"
        ).fetchall() == [(None, None), ("it's ready", b"\x00\xff"), (None, b"\x00\xff")]


def test_conditional_nullability_report_matches_sqlite_writes() -> None:
    """Physical nullability depends on the allocated marker, including inside collection items."""
    model = model_for(DECLARATIONS)
    sql, mapping = compile_model(model, model.relationships())
    conditions = mapping["required_when_present"]
    (collection,) = mapping["collections"]
    child = collection["collection_table"]
    outer = mapping["conditional_defaults"]["Item"]["Details__Quantity"]["presence_column"]
    inner = mapping["conditional_defaults"]["Item"]["Details__OptionalPart__Title"][
        "presence_column"
    ]
    assert conditions["Item"] == {
        "Details__RequiredPart__Payload": outer,
        "Details__OptionalPart__Payload": inner,
    }
    assert conditions[child] == {"value__Payload": "value__present"}
    nested = {
        field["property"]: field
        for field in mapping["structured_properties"]
        if field["owner_table"] == "Item"
    }
    assert nested["Details/RequiredPart"]["parent_presence_column"] == outer
    assert "presence_column" not in nested["Details/RequiredPart"]
    assert nested["Details/OptionalPart"]["parent_presence_column"] == outer
    assert nested["Details/OptionalPart"]["presence_column"] == inner
    optional = mapping["optional_when_present"]
    assert optional["Item"]["Details__Quantity"] == outer
    assert optional["Item"]["Details__OptionalPart__Title"] == inner
    assert optional[child] == {"value__Title": "value__present"}
    fields = mapping["entities"]["Example.Item"]["properties"]
    assert "presence_column" not in fields["Id"]
    for field, marker, required in (
        (fields["Details/RequiredPart/Payload"], outer, True),
        (fields["Details/OptionalPart/Title"], inner, False),
        (collection["item_properties"]["value/Payload"], "value__present", True),
        (collection["item_properties"]["value/Title"], "value__present", False),
    ):
        assert field["presence_column"] == marker
        assert field["required_when_present"] is required
        assert field["required"] is False
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, mapping)
        assert f"Set {inner} to 1 only when {outer} is 1." in html
        assert f"This value is present whenever {outer} is 1." in html
        with pytest.raises(sqlite3.IntegrityError):
            insert(db, "Item", {"Id": 2, inner: 1, "Details__OptionalPart__Payload": b"x"})
        assert f"required when {outer} = 1, NULL when {outer} = 0" in html
        assert f"nullable when {inner} = 1, NULL when {inner} = 0" in html
        insert(db, "Item", {"Id": 1})
        for key, title in enumerate((None, "title"), start=2):
            insert(
                db,
                child,
                {
                    "owner__Id": 1,
                    "ordinal": key,
                    "value__present": 1,
                    "value__Title": title,
                    "value__Payload": b"x",
                },
            )
        with pytest.raises(sqlite3.IntegrityError):
            insert(
                db,
                child,
                {"owner__Id": 1, "ordinal": 0, "value__present": 0, "value__Title": "title"},
            )
        for present, payload in ((1, None), (0, b"x")):
            with pytest.raises(sqlite3.IntegrityError):
                insert(
                    db,
                    child,
                    {
                        "owner__Id": 1,
                        "ordinal": 0,
                        "value__present": present,
                        "value__Payload": payload,
                    },
                )


def test_invalid_conditional_defaults_fail_compilation() -> None:
    with pytest.raises(ValueError, match="DefaultValue violates"):
        recipe(DECLARATIONS.replace('DefaultValue="AP8"', 'DefaultValue="AP8" MaxLength="1"'))
    with pytest.raises(ValueError, match="invalid Edm.Binary DefaultValue"):
        recipe(DECLARATIONS.replace('DefaultValue="AP8"', 'DefaultValue="?"'))


@pytest.mark.parametrize("scoped", [False, True])
def test_delete_resets_nested_reference_to_its_canonical_default(scoped: bool) -> None:
    sets = (
        """<EntityContainer Name="Api"><EntitySet Name="A" EntityType="E.Account"/>
        <EntitySet Name="B" EntityType="E.Account"/></EntityContainer>"""
        if scoped
        else ""
    )
    sql, mapping = recipe("""
      <ComplexType Name="Details"><Property Name="Code" Type="Edm.Decimal" Scale="2" DefaultValue="7.00"/></ComplexType>
      <EntityType Name="Account"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Decimal" Scale="2" Nullable="false"/>
        <NavigationProperty Name="Items" Type="Collection(E.Item)" Partner="Account"><OnDelete Action="SetDefault"/>
        </NavigationProperty></EntityType>
      <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Details" Type="E.Details"/>
        <NavigationProperty Name="Account" Type="E.Account" Partner="Items">
          <ReferentialConstraint Property="Details/Code" ReferencedProperty="Id"/>
        </NavigationProperty></EntityType>""" + sets)
    rule = mapping["conditional_defaults"]["Item"]["Details__Code"]
    assert rule["value"] == "7"
    (relation,) = mapping["relationships"]
    pairs = {target: source for source, target in relation["sql_columns"]}
    scope = {"@set": "Example.Api/A"} if scoped else {}
    fk_scope = {pairs["@set"]: "Example.Api/A"} if scoped else {}
    present: dict[str, SQLiteValue] = {rule["presence_column"]: 1, **fk_scope}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(db, "Account", {"Id": "1", **scope})
        insert(db, "Item", {"Id": 1, **present, "Details__Code": "1"})
        insert(db, "Item", {"Id": 2})
        if scoped:
            insert(db, "Account", {"Id": "7", "@set": "Example.Api/B"})
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Account WHERE Id='1'")
        insert(db, "Account", {"Id": "7", **scope})
        insert(db, "Item", apply_insert_defaults(mapping, "Item", {"Id": 3, **present}))
        db.execute("DELETE FROM Account WHERE Id='1'")
        assert db.execute("SELECT Details__Code FROM Item ORDER BY Id").fetchall() == [
            ("7",),
            (None,),
            ("7",),
        ]
        if scoped:
            assert db.execute(f'SELECT {q(pairs["@set"])} FROM Item WHERE Id=1').fetchone() == (
                "Example.Api/A",
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
