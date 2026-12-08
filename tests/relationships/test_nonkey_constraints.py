"""Run CSDL non-key referential constraints through ordinary SQLite writes."""

import json
import sqlite3
import subprocess
import sys
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from odatasql.sqlite import MappingReport, SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.storage.columns import q


def service(
    *,
    kind: str = "Edm.String",
    key_binding: bool = True,
    action: str = "None",
    default: bool = False,
    scoped: bool = False,
    required: bool = False,
) -> str:
    keys = (
        '<ReferentialConstraint Property="CategoryID" ReferencedProperty="ID"/>'
        if key_binding
        else ""
    )
    id_default = ' DefaultValue="backup"' if default else ""
    sets = (
        """<EntityContainer Name="Service"><EntitySet Name="Main" EntityType="S.Category"/>
           <EntitySet Name="Spare" EntityType="S.Category"/></EntityContainer>"""
        if scoped
        else ""
    )
    nullable = "false" if required else "true"
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop" Alias="S">
        <EntityType Name="Category"><Key><PropertyRef Name="ID"/></Key>
          <Property Name="ID" Type="Edm.String" Nullable="false"/>
          <Property Name="Kind" Type="{kind}"/>
          <NavigationProperty Name="Products" Type="Collection(S.Product)" Partner="Category">
            <OnDelete Action="{action}"/></NavigationProperty></EntityType>
        <EntityType Name="Product"><Key><PropertyRef Name="ID"/></Key>
          <Property Name="ID" Type="Edm.Int32" Nullable="false"/>
          <Property Name="CategoryID" Type="Edm.String" Nullable="{nullable}"{id_default}/>
          <Property Name="CategoryKind" Type="{kind}"/>
          <NavigationProperty Name="Category" Type="S.Category" Nullable="{nullable}" Partner="Products">
            {keys}<ReferentialConstraint Property="CategoryKind" ReferencedProperty="Kind"/>
          </NavigationProperty></EntityType>{sets}</Schema></DataServices></Edmx>"""


def recipe(**options: Any) -> tuple[str, MappingReport]:
    model = Model(service(**options))
    return compile_model(model, model.relationships())


@pytest.mark.parametrize("required", [False, True])
def test_constraint_warnings_compare_declared_navigation_and_property_facets(
    required: bool,
) -> None:
    _, valid = recipe(required=required)
    assert "constraint_nullability_warnings" not in valid
    xml = service(required=required)
    original = f'Name="CategoryID" Type="Edm.String" Nullable="{str(not required).lower()}"'
    model = Model(
        xml.replace(original, original.replace(str(not required).lower(), str(required).lower()))
    )
    _, report = compile_model(model, model.relationships())
    assert report["constraint_nullability_warnings"] == [
        {
            "navigation": "Shop.Product/Category",
            "property": "CategoryID",
            "referenced_property": "ID",
            "expected_nullable": not required,
        }
    ]


def insert(db: sqlite3.Connection, table: str, values: Mapping[str, SQLiteValue]) -> None:
    db.execute(
        f"INSERT INTO {q(table)}({','.join(map(q, values))}) VALUES ({','.join('?' for _ in values)})",
        tuple(values.values()),
    )


def test_cli_keeps_primary_identity_and_enforces_nullable_value_equality(tmp_path: Path) -> None:
    source = tmp_path / "categories.xml"
    source.write_text(service(required=True))
    out = tmp_path / "recipe"
    subprocess.run(
        [sys.executable, "-m", "odatasql.sqlite", str(source), "--out", str(out)], check=True
    )
    report = json.loads((out / "mapping.json").read_bytes())
    (rel,) = report["relationships"]
    assert rel["sql_columns"] == [["CategoryID", "ID"]]
    assert rel["value_constraints"] == [
        {"dependent": "CategoryKind", "principal": "Kind", "columns": ["CategoryKind", "Kind"]}
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((out / "schema.sql").read_text())
        db.execute("INSERT INTO Category VALUES ('a',NULL),('b',''),('c','001'),('d','001')")
        db.execute("INSERT INTO Product VALUES (1,'a',NULL),(2,'b',''),(3,'c','001')")
        for target, kind in [("a", ""), ("b", None), ("c", "1"), ("missing", "001"), (None, None)]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Product VALUES (4,?,?)", (target, kind))
        for update in (
            "UPDATE Product SET CategoryKind='' WHERE ID=1",
            "UPDATE Category SET Kind=NULL WHERE ID='b'",
            "UPDATE Product SET CategoryID='a' WHERE ID=3",
            "DELETE FROM Category WHERE ID='c'",
            "INSERT OR REPLACE INTO Category VALUES ('c','changed')",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(update)
        db.commit()
        # A deferred transaction may change both sides before FK verification.
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute("UPDATE Category SET Kind='new' WHERE ID='c'")
        db.execute("UPDATE Product SET CategoryKind='new' WHERE ID=3")
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("kind", "value", "different"),
    [
        ("Edm.Binary", b"", b"\0"),
        ("Edm.Int32", 0, 1),
        ("Edm.Boolean", 0, 1),
        ("Edm.Decimal", "9007199254740993", "9007199254740992"),
        ("Edm.Duration", "PT0S", "-PT1S"),
        ("Edm.DateTimeOffset", "2024-01-01T00:00:01Z", "2024-01-01T00:00:00Z"),
    ],
)
def test_null_sentinel_cannot_collide_with_a_stored_value(
    kind: str, value: SQLiteValue, different: SQLiteValue
) -> None:
    sql, _ = recipe(kind=kind)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category VALUES ('a',?),('b',NULL)", (value,))
        db.execute("INSERT INTO Product VALUES (1,'a',?),(2,'b',NULL)", (value,))
        for target, supplied in (("a", None), ("a", different), ("b", value)):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Product VALUES (3,?,?)", (target, supplied))


@pytest.mark.parametrize("scoped", [False, True])
def test_constraint_on_nonunique_value_alone_still_identifies_one_target_row(scoped: bool) -> None:
    sql, report = recipe(key_binding=False, scoped=scoped)
    (rel,) = report["relationships"]
    keys = {parent: child for child, parent in rel["sql_columns"]}
    assert keys["ID"] in rel["inferred_key_columns"]
    scope = {"@set": "Shop.Service/Main"} if scoped else {}
    scope_ref = {keys["@set"]: scope["@set"]} if scoped else {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for key in ("a", "b"):
            insert(db, "Category", {"ID": key, "Kind": "same", **scope})
        insert(db, "Product", {"ID": 1, keys["ID"]: "a", "CategoryKind": "same", **scope_ref})
        db.execute("DELETE FROM Category WHERE ID='b'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM Category WHERE ID='a'")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_nonkey_decimal_equality_reports_the_codec_used_on_insert_and_delete_reset() -> None:
    document = service(kind="Edm.Decimal", action="SetDefault", default=True)
    document = document.replace('Type="Edm.Decimal"', 'Type="Edm.Decimal" Scale="variable"')
    document = document.replace(
        'Name="CategoryKind"', 'DefaultValue="0002.500" Name="CategoryKind"'
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    for entity, field in (("Shop.Product", "CategoryKind"), ("Shop.Category", "Kind")):
        assert (
            report["entities"][entity]["properties"][field]["key_codec"]
            == "odatasql.edm.Decimal.to_sql_key"
        )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category VALUES ('backup','2.5'),('old','3')")
        db.execute("INSERT INTO Product(ID) VALUES (1)")
        db.execute("INSERT INTO Product VALUES (2,'old','3')")
        db.execute("DELETE FROM Category WHERE ID='old'")
        assert db.execute("SELECT CategoryID,CategoryKind FROM Product ORDER BY ID").fetchall() == [
            ("backup", "2.5"),
            ("backup", "2.5"),
        ]


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("action", ["SetNull", "SetDefault", "Cascade"])
def test_delete_action_resets_paired_values_and_preserves_scope_for_a_complete_default(
    scoped: bool, action: str
) -> None:
    sql, report = recipe(default=True, scoped=scoped, action=action)
    keys = {parent: child for child, parent in report["relationships"][0]["sql_columns"]}
    scope = {"@set": "Shop.Service/Main"} if scoped else {}
    scope_ref = {keys["@set"]: scope["@set"]} if scoped else {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert(db, "Category", {"ID": "a", "Kind": "k", **scope})
        insert(db, "Product", {"ID": 1, "CategoryID": "a", "CategoryKind": "k", **scope_ref})
        if action == "SetDefault":
            insert(db, "Category", {"ID": "backup", "Kind": "wrong", **scope})
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("DELETE FROM Category WHERE ID='a'")
            db.execute("UPDATE Category SET Kind=NULL WHERE ID='backup'")
        db.execute("DELETE FROM Category WHERE ID='a'")
        expected = {"Cascade": [], "SetNull": [(None, None)], "SetDefault": [("backup", None)]}
        assert (
            db.execute("SELECT CategoryID,CategoryKind FROM Product").fetchall() == expected[action]
        )
        if scoped and action == "SetDefault":
            assert db.execute(f"SELECT {q(keys['@set'])} FROM Product").fetchone() == (
                scope["@set"],
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
def test_reset_reads_deleted_principal_when_dependent_table_is_named_old(
    action: str, scoped: bool
) -> None:
    document = service(action=action, default=True, scoped=scoped).replace("Product", "oLd")
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    keys = {parent: child for child, parent in report["relationships"][0]["sql_columns"]}
    main = {"@set": "Shop.Service/Main"} if scoped else {}
    reference = {keys["@set"]: main["@set"]} if scoped else {}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for key, kind in (("2", "blue"), ("3", "red"), ("unused", None), ("backup", None)):
            insert(db, "Category", {"ID": key, "Kind": kind, **main})
        for row, key, kind in ((2, "2", "blue"), (8, "3", "red")):
            insert(db, "oLd", {"ID": row, "CategoryID": key, "CategoryKind": kind, **reference})
        if scoped:
            insert(db, "Category", {"ID": "3", "Kind": "red", "@set": "Shop.Service/Spare"})
            db.execute("""DELETE FROM Category WHERE "@set"='Shop.Service/Spare'""")
        rows = "SELECT ID, CategoryID, CategoryKind FROM oLd ORDER BY ID"
        db.execute("DELETE FROM Category WHERE ID='unused'")
        assert db.execute(rows).fetchall() == [(2, "2", "blue"), (8, "3", "red")]
        db.execute("DELETE FROM Category WHERE ID='3'")
        reset = "backup" if action == "SetDefault" else None
        assert db.execute(rows).fetchall() == [(2, "2", "blue"), (8, reset, None)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("infer", [False, True])
@pytest.mark.parametrize("action", ["SetNull", "SetDefault"])
def test_case_distinct_navigations_have_independent_keys_and_delete_actions(
    infer: bool, action: str
) -> None:
    def nav(name: str, key: str, value: str, partner: str) -> str:
        key_ref = (
            "" if infer else f'<ReferentialConstraint Property="{key}" ReferencedProperty="ID"/>'
        )
        return f"""<NavigationProperty Name="{name}" Type="S.Category" Partner="{partner}">
            {key_ref}<ReferentialConstraint Property="{value}" ReferencedProperty="Kind"/></NavigationProperty>"""

    def inverse(name: str, partner: str) -> str:
        return f"""<NavigationProperty Name="{name}" Type="Collection(S.Product)" Partner="{partner}">
            <OnDelete Action="{action}"/></NavigationProperty>"""

    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
        <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop" Alias="S">
          <EntityType Name="Category"><Key><PropertyRef Name="ID"/></Key>
            <Property Name="ID" Type="Edm.String" Nullable="false"/><Property Name="Kind" Type="Edm.String"/>
            {inverse("Products", "Category")}{inverse("OtherProducts", "category")}</EntityType>
          <EntityType Name="Product"><Key><PropertyRef Name="ID"/></Key>
            <Property Name="ID" Type="Edm.Int32" Nullable="false"/>
            <Property Name="CategoryID" Type="Edm.String"/><Property Name="CategoryKind" Type="Edm.String"/>
            <Property Name="SecondID" Type="Edm.String" DefaultValue="backup"/><Property Name="SecondKind" Type="Edm.String"/>
            {nav("Category", "CategoryID", "CategoryKind", "Products")}
            {nav("category", "SecondID", "SecondKind", "OtherProducts")}</EntityType>
        </Schema></DataServices></Edmx>"""
    )
    sql, report = compile_model(model, model.relationships())
    keys = {rel["id"]: rel["sql_columns"][0][0] for rel in report["relationships"]}
    first, second = keys["Shop.Product.Category"], keys["Shop.Product.category"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category VALUES ('a','blue'),('b','red'),('backup',NULL)")
        insert(
            db,
            "Product",
            {"ID": 1, first: "a", "CategoryKind": "blue", second: "b", "SecondKind": "red"},
        )
        rows = f"SELECT {q(first)},CategoryKind,{q(second)},SecondKind FROM Product"
        db.execute("DELETE FROM Category WHERE ID='b'")
        reset = "backup" if action == "SetDefault" and not infer else None
        assert db.execute(rows).fetchone() == ("a", "blue", reset, None)
        db.execute("DELETE FROM Category WHERE ID='a'")
        assert db.execute(rows).fetchone() == (None, None, reset, None)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_reset_of_optional_complex_member_preserves_an_absent_parent() -> None:
    document = service(action="SetDefault", default=True)
    member = '<ComplexType Name="Detail"><Property Name="Code" Type="Edm.String" DefaultValue="new"/></ComplexType>'
    document = document.replace(
        '<EntityType Name="Product">', member + '<EntityType Name="Product">'
    )
    document = document.replace(
        '<Property Name="CategoryKind" Type="Edm.String"/>',
        '<Property Name="Details" Type="S.Detail"/>',
    )
    document = document.replace(
        'Property="CategoryKind" ReferencedProperty', 'Property="Details/Code" ReferencedProperty'
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    assert report["relationships"][0]["value_constraints"][0]["columns"] == [
        "Details__Code",
        "Kind",
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category VALUES ('a',NULL),('backup',NULL)")
        db.execute("INSERT INTO Product(ID,CategoryID) VALUES (1,'a')")
        db.execute("DELETE FROM Category WHERE ID='a'")
        assert db.execute(
            "SELECT CategoryID,Details__present,Details__Code FROM Product"
        ).fetchone() == ("backup", 0, None)


def test_optional_reference_rebinding_checks_the_target_set_and_value_together() -> None:
    sql, report = recipe(scoped=True)
    keys = {parent: child for child, parent in report["relationships"][0]["sql_columns"]}
    main, spare = "Shop.Service/Main", "Shop.Service/Spare"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for origin, kind in ((main, "blue"), (spare, "red")):
            insert(db, "Category", {"@set": origin, "ID": "a", "Kind": kind})
        insert(
            db, "Product", {"ID": 1, "CategoryID": "a", keys["@set"]: main, "CategoryKind": "blue"}
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f"UPDATE Product SET {q(keys['@set'])}=?", (spare,))
        db.execute(f"UPDATE Product SET {q(keys['@set'])}=?, CategoryKind='red'", (spare,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_partial_composite_key_infers_only_the_missing_component() -> None:
    document = service().replace(
        '<Key><PropertyRef Name="ID"/></Key>',
        """
        <Key><PropertyRef Name="ID"/><PropertyRef Name="Area"/></Key>
        <Property Name="Area" Type="Edm.Int32" Nullable="false"/>""",
        1,
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    (rel,) = report["relationships"]
    (area,) = rel["inferred_key_columns"]
    assert dict(rel["sql_columns"]) == {"CategoryID": "ID", area: "Area"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category(ID,Area,Kind) VALUES ('a',1,'first'),('a',2,'second')")
        for absent_or_wrong in (None, 1):
            with pytest.raises(sqlite3.IntegrityError):
                insert(
                    db,
                    "Product",
                    {"ID": 1, "CategoryID": "a", area: absent_or_wrong, "CategoryKind": "second"},
                )
        insert(db, "Product", {"ID": 1, "CategoryID": "a", area: 2, "CategoryKind": "second"})
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_multiple_nonkey_fields_must_match_on_the_same_target_row() -> None:
    document = service().replace(
        '<EntityType Name="Category">',
        """
        <EnumType Name="Status"><Member Name="Open"/><Member Name="Closed"/></EnumType>
        <EntityType Name="Category"><Property Name="State" Type="S.Status"/>""",
    )
    document = document.replace(
        '<EntityType Name="Product">',
        """
        <EntityType Name="Product"><Property Name="State" Type="Shop.Status"/>""",
    )
    document = document.replace(
        '<ReferentialConstraint Property="CategoryKind"',
        """
        <ReferentialConstraint Property="State" ReferencedProperty="State"/>
        <ReferentialConstraint Property="CategoryKind" """,
    )
    model = Model(document)
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category(ID,Kind,State) VALUES ('a','blue',1),('b','red',0)")
        db.execute("INSERT INTO Product(ID,CategoryID,CategoryKind,State) VALUES (1,'a','blue',1)")
        for wrong in (0, None):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Product SET State=?", (wrong,))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_two_dependent_properties_must_each_equal_the_same_principal_property() -> None:
    document = (
        service()
        .replace(
            '<Property Name="CategoryKind"',
            '<Property Name="Copy" Type="Edm.String"/>' '<Property Name="CategoryKind"',
        )
        .replace(
            '<ReferentialConstraint Property="CategoryKind"',
            '<ReferentialConstraint Property="Copy" ReferencedProperty="Kind"/>'
            '<ReferentialConstraint Property="CategoryKind"',
        )
    )
    model = Model(document)
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Category VALUES ('a','blue')")
        db.execute(
            "INSERT INTO Product(ID,CategoryID,CategoryKind,Copy) VALUES (1,'a','blue','blue')"
        )
        for column in ("Copy", "CategoryKind"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f"UPDATE Product SET {column}=NULL")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_nonkey_constraint_requires_compatible_declared_types() -> None:
    document = service().replace(
        'Name="CategoryKind" Type="Edm.String"', 'Name="CategoryKind" Type="Edm.Int32"'
    )
    model = Model(document)
    with pytest.raises(ValueError, match="incompatible field types for CategoryKind and Kind"):
        compile_model(model, model.relationships())


def test_unsupported_value_equality_identifies_the_property() -> None:
    with pytest.raises(
        ValueError,
        match=r"Product.CategoryKind: non-key referential equality.*Edm.GeometryLineString",
    ):
        recipe(kind="Edm.GeometryLineString")


@pytest.mark.parametrize("kind", ["Single", "Double"])
def test_named_float_relationships_use_odata_equality_in_stock_sqlite(kind: str) -> None:
    document = service(kind="S.Reading").replace(
        '<EntityType Name="Category">',
        f'<TypeDefinition Name="Reading" UnderlyingType="Edm.{kind}"/><EntityType Name="Category">',
    )
    model = Model(document)
    sql, report = compile_model(model, model.relationships())
    assert report["relationships"][0]["value_constraints"][0]["columns"] == ["CategoryKind", "Kind"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        values = [
            (0, "-0"),
            ("-0", 0.0),
            ("INF", float("inf")),
            (float("-inf"), "-INF"),
            (12.5, 12.5),
            (2**-149, 2**-149),
            (None, None),
        ]
        for i, (parent, child) in enumerate(values):
            db.execute("INSERT INTO Category VALUES (?,?)", (str(i), parent))
            db.execute("INSERT INTO Product VALUES (?,?,?)", (i, str(i), child))
            for bad in ("NaN", 7.0):
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("UPDATE Product SET CategoryKind=? WHERE ID=?", (bad, i))
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("UPDATE Category SET Kind=? WHERE ID=?", (bad, str(i)))
        db.execute("INSERT INTO Category VALUES ('missing-reading','NaN')")
        db.execute("INSERT INTO Product VALUES (100,NULL,'NaN')")
        for child in ("NaN", None, 0, "INF"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE Product SET CategoryID='missing-reading',CategoryKind=? WHERE ID=100",
                    (child,),
                )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize(
    ("kind", "facet", "zero", "other"),
    [
        ("Edm.Double", "", "-0", 1.5),
        ("Edm.Decimal", ' Scale="floating"', "0", "1.5"),
    ],
)
def test_one_column_can_be_both_principal_and_dependent_with_nan(
    kind: str, facet: str, zero: str, other: float | str
) -> None:
    model = Model(
        f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Tree">
        <EntityType Name="Node"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="ParentId" Type="Edm.Int32"/>
          <Property Name="Value" Type="{kind}"{facet}/>
          <NavigationProperty Name="Parent" Type="Tree.Node">
            <ReferentialConstraint Property="ParentId" ReferencedProperty="Id"/>
            <ReferentialConstraint Property="Value" ReferencedProperty="Value"/>
          </NavigationProperty></EntityType>
      </Schema></DataServices></Edmx>"""
    )
    sql, _ = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Node VALUES (1,NULL,?), (2,1,?), (3,NULL,'NaN')", (zero, zero))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Node SET ParentId=3 WHERE Id=3")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Node SET ParentId=3,Value='NaN' WHERE Id=2")
        db.commit()
        db.execute("BEGIN")
        db.execute("PRAGMA defer_foreign_keys=ON")
        db.execute("UPDATE Node SET Value=? WHERE Id=1", (other,))
        db.execute("UPDATE Node SET Value=? WHERE Id=2", (other,))
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
