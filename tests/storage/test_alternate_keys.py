"""Verify alternate-key lookup, independent resource scopes and constraint updates."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing

import pytest

from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model

CORE = "Org.OData.Core.V1"
NS = "http://docs.oasis-open.org/odata/ns/"


def key(*paths: str) -> str:
    refs = "".join(
        f'<Record><PropertyValue Property="Name" PropertyPath="{path}"/></Record>' for path in paths
    )
    return f'<Record><PropertyValue Property="Key"><Collection>{refs}</Collection></PropertyValue></Record>'


def annotation(*keys: str, term: str = "V.AlternateKeys") -> str:
    return f'<Annotation Term="{term}"><Collection>{"".join(keys)}</Collection></Annotation>'


def compile_catalog(
    *,
    on_entity: str = "",
    on_set: str = "",
    groups: str = "",
    extra: str = "",
    references: Mapping[str, str | bytes] | None = None,
) -> tuple[str, MappingReport]:
    model = Model(
        f"""<Edmx xmlns="{NS}edmx" Version="4.01">
        <Reference Uri="core.xml"><Include Namespace="{CORE}" Alias="V"/></Reference>
        <DataServices><Schema xmlns="{NS}edm" Namespace="Catalog" Alias="C">
        <ComplexType Name="Contact"><Property Name="Code" Type="Edm.String"/></ComplexType>
        <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Price" Type="Edm.Decimal" Scale="variable"/>
        <Property Name="Contact" Type="C.Contact"/><Property Name="Contact__Code" Type="Edm.String"/>
        {on_entity}</EntityType>
        <EntityContainer Name="Service"><EntitySet Name="People" EntityType="C.Person">{on_set}</EntitySet>
        </EntityContainer>{groups}{extra}</Schema></DataServices></Edmx>""",
        references=references,
    )
    return compile_model(model, model.relationships())


@pytest.mark.parametrize("out_of_line", [False, True])
@pytest.mark.parametrize("linked", [False, True])
def test_composite_key_uses_physical_columns_and_url_alias(out_of_line: bool, linked: bool) -> None:
    composite = key("Contact/Code", "Price").replace(
        'PropertyPath="Contact/Code"/>',
        "><PropertyPath>Contact/Code</PropertyPath></PropertyValue>"
        '<PropertyValue Property="Alias"><String>ContactCode</String></PropertyValue>',
    )
    ann = annotation(composite, key("Contact__Code"))
    groups = f'<Annotations Target="C.Person">{ann}</Annotations>' if out_of_line else ""
    refs = (
        {
            "core.xml": f'<Edmx xmlns="{NS}edmx" Version="4.01"><DataServices>'
            f'<Schema xmlns="{NS}edm" Namespace="{CORE}"/></DataServices></Edmx>'
        }
        if linked
        else None
    )
    sql, report = compile_catalog(
        on_entity="" if out_of_line else ann, groups=groups, references=refs
    )
    first, second = report["alternate_keys"]
    assert first["aliases"] == {"Contact/Code": "ContactCode"}
    assert first["columns"] == ["@set", "Contact__Code__2", "Price"]
    assert second["columns"] == ["@set", "Contact__Code"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = (
            'INSERT INTO Person ("@set", Id, Contact__present, Contact__Code__2, Price, Contact__Code) '
            "VALUES (?, ?, 1, ?, ?, ?)"
        )
        db.execute(insert, ("Catalog.Service/People", 1, "A", "1.5", "one"))
        db.execute(insert, ("SomeOtherCollection", 1, "A", "1.5", "one"))
        db.execute(insert, ("Catalog.Service/People", 2, "A", "2", "two"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("UPDATE Person SET Price='1.5' WHERE Id=2")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("Catalog.Service/People", 3, "A", "1.50", "three"))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, ("Catalog.Service/People", 3, "B", "10", "two"))
        # Rows without a complete alternate key can still be stored by primary key.
        db.execute(insert, ("Catalog.Service/People", 3, "A", None, None))
        db.execute(insert, ("Catalog.Service/People", 4, "A", None, None))
        assert db.execute(
            'SELECT Id FROM Person WHERE "@set"=? AND Contact__Code__2=? AND Price=?',
            ("Catalog.Service/People", "A", "1.5"),
        ).fetchall() == [(1,)]


@pytest.mark.parametrize("out_of_line", [False, True])
def test_set_key_applies_only_to_rows_loaded_from_that_origin(out_of_line: bool) -> None:
    ann = annotation(key("Contact__Code"))
    groups = f'<Annotations Target="C.Service/People">{ann}</Annotations>' if out_of_line else ""
    sql, report = compile_catalog(on_set="" if out_of_line else ann, groups=groups)
    (alternate,) = report["alternate_keys"]
    assert alternate["target"] == alternate["origin"] == "Catalog.Service/People"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = 'INSERT INTO Person ("@set", Id, Contact__Code) VALUES (?, ?, ?)'
        db.execute(insert, (alternate["origin"], 1, "A"))
        db.executemany(insert, [("Outside", 1, "A"), ("Outside", 2, "A")])
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute('UPDATE Person SET "@set"=? WHERE Id=2', (alternate["origin"],))
        assert db.execute("SELECT count(*) FROM Person").fetchone() == (3,)


def test_unsupported_keys_reported_individually_without_enforcing_part_of_tuple() -> None:
    nav = (
        '<NavigationProperty Name="Peers" Type="Collection(C.Person)">'
        + annotation(key("Price"))
        + "</NavigationProperty>"
    )
    ann = annotation(key("Price", "Peers/Id"), key("Contact__Code"))
    sql, report = compile_catalog(
        on_entity=nav + ann, on_set='<Annotation Term="V.AlternateKeys"><If/></Annotation>'
    )
    assert [item["status"] for item in report["alternate_keys"]] == [
        "application",
        "sqlite",
        "application",
        "application",
    ]
    assert report["alternate_keys"][0]["properties"] == ["Price", "Peers/Id"]
    assert sql.count("CREATE UNIQUE INDEX") == 1
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            """INSERT INTO Person ("@set", Id, Price) VALUES ('s',1,'1.50'),('s',2,'1.50')"""
        )


@pytest.mark.parametrize("group_qualifier", [False, True])
def test_qualified_annotations_preserve_context_without_global_enforcement(
    group_qualifier: bool,
) -> None:
    ann = annotation(key("Price"))
    if group_qualifier:
        sql, report = compile_catalog(
            groups=f'<Annotations Target="C.Person" Qualifier="Regional">{ann}</Annotations>'
        )
    else:
        sql, report = compile_catalog(
            on_entity=ann.replace("<Annotation ", '<Annotation Qualifier="Regional" ')
        )
    (item,) = report["alternate_keys"]
    assert (item["qualifier"], item["status"]) == ("Regional", "application")
    assert "CREATE UNIQUE INDEX" not in sql
    assert "set_column" not in report["entities"]["Catalog.Person"]


@pytest.mark.parametrize(
    ("refs", "match"),
    [
        (key("Id", "Id"), "repeats"),
        (
            key("Price").replace(
                'PropertyPath="Price"/>',
                'PropertyPath="Price"/><PropertyValue Property="Alias" String="Id"/>',
            ),
            "alias Id is ambiguous",
        ),
    ],
)
def test_invalid_key_declarations_fail_before_emitting_sql(refs: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        compile_catalog(on_entity=annotation(refs))


@pytest.mark.parametrize(
    "name",
    [
        '<PropertyValue Property="Name" PropertyPath="Price"><PropertyPath>Id</PropertyPath>'
        "<String>other</String></PropertyValue>",
        '<PropertyValue Property="Name" PropertyPath="Price" String="Id"/>',
        '<PropertyValue Property="Name"><PropertyPath>Price</PropertyPath>'
        "<PropertyPath>Id</PropertyPath></PropertyValue>",
    ],
)
def test_conflicting_key_member_expressions_fail_compilation(name: str) -> None:
    member = '<PropertyValue Property="Name" PropertyPath="Price"/>'
    with pytest.raises(ValueError, match="single CSDL expression"):
        compile_catalog(on_entity=annotation(key("Price").replace(member, name)))


@pytest.mark.parametrize(
    ("member", "enforced"),
    [
        ('<PropertyValue Property="Name" PropertyPath="Price"/>', True),
        (
            '<PropertyValue Property="Name"><PropertyPath>Price</PropertyPath>'
            '<Annotation Term="V.Description" String="Lookup price"/></PropertyValue>',
            True,
        ),
        (
            '<PropertyValue Property="Name"><If><Bool>true</Bool><PropertyPath>Price</PropertyPath>'
            "<PropertyPath>Id</PropertyPath></If></PropertyValue>",
            False,
        ),
    ],
)
def test_literal_and_dynamic_key_paths_control_sqlite_uniqueness(
    member: str, enforced: bool
) -> None:
    original = '<PropertyValue Property="Name" PropertyPath="Price"/>'
    sql, report = compile_catalog(on_entity=annotation(key("Price").replace(original, member)))
    (mapping,) = report["alternate_keys"]
    assert mapping["status"] == ("sqlite" if enforced else "application")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = """INSERT INTO Person ("@set", Id, Price) VALUES ('people', ?, '5')"""
        db.execute(insert, (1,))
        if enforced:
            assert mapping["columns"] == ["@set", "Price"]
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute(insert, (2,))
        else:
            db.execute(insert, (2,))


@pytest.mark.parametrize(
    ("owner", "attribute"),
    [
        ('<Annotation Term="V.AlternateKeys"', ' String="ambiguous"'),
        ('<PropertyValue Property="Key"', ' Path="OtherKeys"'),
    ],
)
def test_collection_expression_rejects_competing_inline_value(owner: str, attribute: str) -> None:
    ann = annotation(key("Price")).replace(owner, owner + attribute)
    with pytest.raises(ValueError, match="single CSDL expression"):
        compile_catalog(on_entity=ann)


@pytest.mark.parametrize(
    "record",
    [
        '<Record><PropertyValue Property="Key"><Collection/></PropertyValue>'
        '<PropertyValue Property="Key"><Collection/></PropertyValue></Record>',
        key("Price").replace(
            'PropertyPath="Price"/>',
            'PropertyPath="Price"/><PropertyValue Property="Name" PropertyPath="Id"/>',
        ),
        key("Price").replace(
            'PropertyPath="Price"/>',
            'PropertyPath="Price"/><PropertyValue Property="Alias" String="First"/>'
            '<PropertyValue Property="Alias" String="Second"/>',
        ),
    ],
)
def test_repeated_assignments_in_alternate_key_records_fail_compilation(record: str) -> None:
    with pytest.raises(ValueError, match="assigns .* more than once"):
        compile_catalog(on_entity=annotation(record))


@pytest.mark.parametrize("out_of_line", [False, True])
@pytest.mark.parametrize(
    ("outer", "inner", "enforced"),
    [
        ("V.AlternateKey", CORE + ".PropertyRef", True),
        ("C.LocalKey", "C.LocalRef", True),
        ("C.Contact", "V.PropertyRef", False),
        ("V.AlternateKey", "C.Contact", False),
        ("V.AlternateKey", "C.Missing", False),
        ("V.AlternateKey", "C.AbstractRef", False),
    ],
)
def test_typed_records_control_only_their_own_key(
    out_of_line: bool, outer: str, inner: str, enforced: bool
) -> None:
    types = """
        <ComplexType Name="LocalKey" BaseType="V.AlternateKey"/>
        <ComplexType Name="AbstractRef" Abstract="true" BaseType="V.PropertyRef"/>
        <ComplexType Name="LocalRef" BaseType="C.AbstractRef"/>"""
    typed = (
        f'<Record Type="{outer}"><PropertyValue Property="Key"><Collection><Record Type="{inner}">'
        '<PropertyValue Property="Name" PropertyPath="Price"/></Record></Collection></PropertyValue></Record>'
    )
    ann = annotation(typed, key("Contact__Code"))
    sql, report = compile_catalog(
        on_entity="" if out_of_line else ann,
        groups=f'<Annotations Target="C.Person">{ann}</Annotations>' if out_of_line else "",
        extra=types,
    )
    price, code = report["alternate_keys"]
    assert price["status"] == ("sqlite" if enforced else "application")
    assert code["status"] == "sqlite"
    if not enforced:
        assert (inner if outer == "V.AlternateKey" else outer).split(".")[-1] in price["reason"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        insert = """INSERT INTO Person ("@set", Id, Price, Contact__Code) VALUES ('s', ?, ?, ?)"""
        db.execute(insert, (1, "5", "first"))
        if enforced:
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute(insert, (2, "5", "second"))
        else:
            db.execute(insert, (2, "5", "second"))
        with pytest.raises(sqlite3.IntegrityError, match="Contact__Code"):
            db.execute(insert, (3, "6", "first"))


def test_linked_inline_record_type_uses_the_base_declarations_alias_scope() -> None:
    vocabulary = f"""<Edmx xmlns="{NS}edmx" Version="4.01"><DataServices>
        <Schema xmlns="{NS}edm" Namespace="{CORE}" Alias="Internal">
            <ComplexType Name="AlternateKey"/><ComplexType Name="PropertyRef"/>
            <ComplexType Name="ExtendedKey" BaseType="Internal.AlternateKey"/>
        </Schema></DataServices></Edmx>"""
    typed = key("Price").replace("<Record>", '<Record Type="V.ExtendedKey">', 1)
    typed = typed.replace("<Record>", '<Record Type="V.PropertyRef">', 1)
    sql, report = compile_catalog(on_entity=annotation(typed), references={"core.xml": vocabulary})
    (mapping,) = report["alternate_keys"]
    assert mapping["status"] == "sqlite"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("""INSERT INTO Person ("@set", Id, Price) VALUES ('s',1,'5'),('s',2,'5')""")


def test_unrelated_vocabulary_with_same_term_name_has_no_effect() -> None:
    sql, report = compile_catalog(on_entity=annotation(key("Price"), term="Catalog.AlternateKeys"))
    assert "alternate_keys" not in report
    assert "CREATE UNIQUE INDEX" not in sql


def test_joined_key_rejects_duplicate_inserts_and_updates_on_either_table() -> None:
    extra = (
        '<EntityType Name="Reader" BaseType="C.Person"><Property Name="Branch" Type="Edm.String"/>'
        + annotation(key("Branch", "Contact__Code"))
        + "</EntityType>"
    )
    sql, report = compile_catalog(extra=extra)
    (item,) = report["alternate_keys"]
    assert (item["target"], item["properties"], item["status"]) == (
        "Catalog.Reader",
        ["Branch", "Contact__Code"],
        "sqlite",
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Person ("@set",Id,Contact__Code)
                   VALUES ('s',1,'A'),('s',2,'B'),('s',3,'A'),('other',1,'A'),('s',4,'A')""")
        insert = 'INSERT INTO Reader ("@set",Id,Branch) VALUES (?,?,?)'
        db.executemany(insert, [("s", 1, "x"), ("s", 2, "x"), ("s", 3, "y"), ("other", 1, "x")])
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute(insert, ("s", 4, "x"))
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("UPDATE Reader SET Branch='x' WHERE Id=3")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("UPDATE Person SET Contact__Code='A' WHERE Id=2")
        db.execute("UPDATE Reader SET Branch=NULL WHERE Id=3")
        db.execute(insert, ("s", 4, None))
        db.execute("DELETE FROM Reader WHERE \"@set\"='s' AND Id=1")
        db.execute("UPDATE Reader SET Branch='x' WHERE Id=4")
        lookup = f'SELECT "{item["identity_columns"]["Id"]}" FROM "{item["view"]}" WHERE "@set"=? AND Branch=? AND Contact__Code=?'
        assert db.execute(lookup, ("s", "x", "A")).fetchall() == [(4,)]


@pytest.mark.parametrize("set_specific", [False, True])
def test_inherited_only_key_is_unique_within_annotated_subtype_and_set(set_specific: bool) -> None:
    ann = annotation(key("Contact/Code"))
    reader = (
        '<EntityType Name="Reader" BaseType="C.Person">'
        + ("" if set_specific else ann)
        + "</EntityType>"
    )
    sets = (
        '<EntityContainer Name="Branches"><EntitySet Name="Readers" EntityType="C.Reader">'
        + (ann if set_specific else "")
        + "</EntitySet></EntityContainer>"
    )
    sql, report = compile_catalog(extra=reader + sets)
    (item,) = report["alternate_keys"]
    origin = "Catalog.Branches/Readers"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.executemany(
            'INSERT INTO Person ("@set", Id, Contact__present, Contact__Code__2) VALUES (?, ?, 1, ?)',
            [(scope, i, "A") for scope in (origin, "outside") for i in (1, 2)],
        )
        put = 'INSERT INTO Reader ("@set", Id) VALUES (?, ?)'
        db.execute(put, (origin, 1))
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute(put, (origin, 2))
        db.execute(put, ("outside", 1))
        if set_specific:
            db.execute(put, ("outside", 2))
            assert db.execute(f'SELECT count(*) FROM "{item["view"]}"').fetchone() == (1,)
        else:
            with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
                db.execute(put, ("outside", 2))


@pytest.mark.parametrize("last", ["Record", "Edition", "Printed"])
def test_joined_key_handles_deferred_inserts_and_local_identity_changes(last: str) -> None:
    extra = (
        '<EntityType Name="Record" Abstract="true"><Property Name="Price" Type="Edm.Decimal" Scale="variable"/></EntityType>'
        '<EntityType Name="Edition" BaseType="C.Record"><Key><PropertyRef Name="Year"/><PropertyRef Name="No"/></Key>'
        '<Property Name="Year" Type="Edm.Int32" Nullable="false"/><Property Name="No" Type="Edm.Int32" Nullable="false"/>'
        '</EntityType><EntityType Name="Printed" BaseType="C.Edition"><Property Name="Color" Type="Edm.String"/>'
        + annotation(key("Price", "Color"))
        + "</EntityType>"
    )
    sql, report = compile_catalog(extra=extra)
    (item,) = report["alternate_keys"]
    inserts = {
        "Record": 'INSERT INTO Record ("@set","@id",Price) VALUES (?,?,?)',
        "Edition": 'INSERT INTO Edition ("@set","@id",Year,No) VALUES (?,?,?,?)',
        "Printed": 'INSERT INTO Printed ("@set",Year,No,Color) VALUES (?,?,?,?)',
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("PRAGMA defer_foreign_keys=ON")
        for i, amount in ((1, "1.5"), (2, "2")):
            db.execute(inserts["Record"], ("s", str(i), amount))
            db.execute(inserts["Edition"], ("s", str(i), 2020, i))
            db.execute(inserts["Printed"], ("s", 2020, i, "blue"))
        # Moving a subtype to a different base row can change an alternate
        # key even if the UPDATE names none of the key's value properties.
        db.execute(inserts["Record"], ("s", "extra", "1.5"))
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("""UPDATE Edition SET "@id"='extra' WHERE No=2""")
        # The failed move leaves this staging row without a concrete subtype.
        db.execute("""DELETE FROM Record WHERE "@id"='extra'""")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("""UPDATE Record SET Price='1.50' WHERE "@id"='2'""")
        rows = {
            "Record": ("s", "3", "1.5"),
            "Edition": ("s", "3", 2020, 3),
            "Printed": ("s", 2020, 3, "blue"),
        }
        for table in inserts:
            if table != last:
                db.execute(inserts[table], rows[table])
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute(inserts[last], rows[last])
        rows["Record"] = ("s", "3", "3")
        if last != "Record":
            db.execute("""UPDATE Record SET Price='3' WHERE "@id"='3'""")
        db.execute(inserts[last], rows[last])
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        cols = ", ".join('"' + item["identity_columns"][k] + '"' for k in ("Year", "No"))
        assert db.execute(
            f'SELECT {cols} FROM "{item["view"]}" WHERE Price=? AND Color=?', ("3", "blue")
        ).fetchall() == [(2020, 3)]


def test_joined_key_compares_case_distinct_members_and_rolls_back_whole_statement() -> None:
    extra = (
        '<EntityType Name="Reader" BaseType="C.Person"><Property Name="price" Type="Edm.String"/>'
        + annotation(key("price", "Price"))
        + "</EntityType>"
    )
    sql, report = compile_catalog(extra=extra)
    (item,) = report["alternate_keys"]
    assert len(set(c.lower() for c in item["columns"])) == 3
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Person ("@set",Id,Price) VALUES ('s',1,'1'),('s',2,'1')""")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("""INSERT INTO Reader ("@set",Id,price) VALUES ('s',1,'A'),('s',2,'A')""")
        assert db.execute("SELECT count(*) FROM Reader").fetchone() == (0,)
        db.execute("""INSERT INTO Reader ("@set",Id,price) VALUES ('s',1,'A'),('s',2,'B')""")


def test_joined_view_preserves_case_distinct_members_of_composite_identity() -> None:
    extra = (
        '<EntityType Name="Book"><Key><PropertyRef Name="Id"/><PropertyRef Name="id"/></Key>'
        '<Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="id" Type="Edm.Int32" Nullable="false"/>'
        '<Property Name="Issue" Type="Edm.String"/></EntityType><EntityType Name="Printing" BaseType="C.Book">'
        + annotation(key("Issue"))
        + "</EntityType>"
    )
    sql, report = compile_catalog(extra=extra)
    (item,) = report["alternate_keys"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            """INSERT INTO Book ("@set", Id,id__2,Issue) VALUES ('s',1,2,'A'),('s',1,3,'A')"""
        )
        db.execute("""INSERT INTO Printing ("@set",Id,id__2) VALUES ('s',1,2)""")
        k = item["identity_columns"]
        assert db.execute(f'SELECT "{k["Id"]}", "{k["id"]}" FROM "{item["view"]}"').fetchone() == (
            1,
            2,
        )
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("""INSERT INTO Printing ("@set",Id,id__2) VALUES ('s',1,3)""")


def test_sparse_key_in_deep_hierarchy_uses_only_tables_supplying_identity_or_values() -> None:
    types = []
    parent = "Person"
    for i in range(65):
        types.append(f'<EntityType Name="Level{i}" BaseType="C.{parent}"/>')
        parent = f"Level{i}"
    types.append(
        f'<EntityType Name="Leaf" BaseType="C.{parent}"><Property Name="Code" Type="Edm.String"/>'
        + annotation(key("Price", "Code"))
        + "</EntityType>"
    )
    sql, report = compile_catalog(extra="".join(types))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Person ("@set",Id,Price) VALUES ('s',1,'1'),('s',2,'1')""")
        for table in report["entities"]["Catalog.Leaf"]["write_tables"][1:-1]:
            db.execute(f"""INSERT INTO "{table}" ("@set",Id) VALUES ('s',1),('s',2)""")
        db.execute("""INSERT INTO Leaf ("@set",Id,Code) VALUES ('s',1,'A')""")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("""INSERT INTO Leaf ("@set",Id,Code) VALUES ('s',2,'A')""")


def test_key_with_values_from_more_than_64_tables_enforces_the_complete_tuple() -> None:
    types = []
    parent = "Person"
    paths = ["Price"]
    for i in range(65):
        name = f"Level{i}"
        paths.append(f"Value{i}")
        ann = annotation(key(*paths)) if i == 64 else ""
        types.append(
            f'<EntityType Name="{name}" BaseType="C.{parent}">'
            f'<Property Name="Value{i}" Type="Edm.Int32"/>{ann}</EntityType>'
        )
        parent = name
    sql, report = compile_catalog(extra="".join(types))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("""INSERT INTO Person ("@set",Id,Price) VALUES ('s',1,'1'),('s',2,'2')""")
        for i in range(65):
            db.execute(f"""INSERT INTO Level{i} ("@set",Id,Value{i}) VALUES ('s',1,1),('s',2,1)""")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("UPDATE Person SET Price='1' WHERE Id=2")
        db.execute("UPDATE Level63 SET Value63=2 WHERE Id=2")
        db.execute("UPDATE Person SET Price='1' WHERE Id=2")
        with pytest.raises(sqlite3.IntegrityError, match="Duplicate alternate key"):
            db.execute("UPDATE Level63 SET Value63=1 WHERE Id=2")
        (item,) = report["alternate_keys"]
        assert db.execute(f'SELECT count(*) FROM "{item["view"]}"').fetchone() == (2,)


def test_base_type_key_rejects_duplicates_across_sibling_subtypes() -> None:
    children = '<EntityType Name="Reader" BaseType="C.Person"/><EntityType Name="Writer" BaseType="C.Person"/>'
    sql, _ = compile_catalog(on_entity=annotation(key("Contact__Code")), extra=children)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute(
            """INSERT INTO Person ("@set",Id,Contact__Code) VALUES ('s',1,'X'),('s',2,'Y')"""
        )
        db.execute("""INSERT INTO Reader ("@set",Id) VALUES ('s',1)""")
        db.execute("""INSERT INTO Writer ("@set",Id) VALUES ('s',2)""")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("UPDATE Person SET Contact__Code='X' WHERE Id=2")
