"""Inspect the property rows and fragment links in the offline HTML recipe."""

import sqlite3
from collections.abc import Iterable
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

import pytest

from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model
from odatasql.sqlite.recipe import compile_recipe
from odatasql.sqlite.render.html_view import schema_html


class Page(HTMLParser):
    """Collect property rows and fragment links from the generated HTML."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.queries: list[str] = []
        self.ids: list[str] = []
        self.links: list[str] = []
        self.rows: dict[tuple[str, str], tuple[list[str], list[str]]] = {}
        self.group: str | None = None
        self.cell: list[str] | None = None
        self.cells: list[list[str]] = []
        self.feed(text)

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        attrs = dict(attributes)
        if (anchor := attrs.get("id")) is not None:
            self.ids.append(anchor)
        if tag == "a":
            href = attrs["href"]
            assert href is not None
            self.links.append(href)
        if tag == "th" and attrs.get("scope") == "rowgroup":
            self.cell = []
        if tag == "tr":
            self.cells = []
        if tag == "td":
            self.cell = []
            self.cells.append(self.cell)

    def handle_data(self, data: str) -> None:
        if data.startswith(("SELECT ", "WITH RECURSIVE ")):
            self.queries.append(data)
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "th" and self.cell is not None:
            self.group = "".join(self.cell)
        if tag in {"th", "td"}:
            self.cell = None
        if tag == "tr" and self.cells:
            assert self.group is not None
            source, storage = self.cells
            self.rows[self.group, source[0]] = (source[1:], storage)


def render(xml: str | bytes, projections: Iterable[tuple[str, str, str]] = ()) -> Page:
    """Compile the model and check that every fragment link resolves in the rendered page."""
    model = Model(xml)
    sql, report = compile_model(model, model.relationships(), open_properties=projections)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        page = Page(schema_html(db, model, report))
    assert len(set(page.ids)) == len(page.ids)
    assert all(link[1:] in page.ids for link in page.links if link.startswith("#"))
    return page


def test_allowed_value_coverage_links_enforced_domains_and_explains_other_targets() -> None:
    annotation = (
        '<Annotation Term="Org.OData.Validation.V1.AllowedValues"><Collection/></Annotation>'
    )
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <TypeDefinition Name="Unused" UnderlyingType="Edm.String">{annotation}</TypeDefinition>
      <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Status" Type="Edm.String">{annotation}
          {annotation.replace("<Annotation ", '<Annotation Qualifier="Tablet" ')}</Property>
      </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
        assert "AllowedValues coverage" not in schema_html(db, None, {})
    coverage = html.split("<summary>AllowedValues coverage</summary>")[1].split("</details>")[0]
    assert "<code>Demo.Item/Status</code> → " in coverage
    (link,) = Page(coverage).links
    assert f'<li id="{link[1:]}"><strong></strong> <code>Status</code>' in html
    assert (
        "<code>Demo.Item/Status#Tablet</code> · qualifier requires application selection"
        in coverage
    )
    assert "<code>Demo.Unused</code>" in coverage.split("No mapped SQLite column")[1]


def test_html_shows_declared_literals_with_empty_string_and_null_distinct() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <EntityType Name="Item"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Status" Type="Edm.String">
          <Annotation Term="Org.OData.Validation.V1.AllowedValues"><Collection>
            <Record><PropertyValue Property="Value" String=""/></Record>
            <Record><PropertyValue Property="Value" String="&lt;open&gt;"/>
              <Annotation Term="Org.OData.Core.V1.Description"><String>Available &amp; ready</String></Annotation>
              <Annotation Term="Org.OData.Core.V1.Description" Qualifier="Short" String="&lt;ready&gt;"/>
              <Annotation Term="Org.OData.Core.V1.Description" Qualifier="Long"><String>Ready for use</String></Annotation>
            </Record>
            <Record/>
          </Collection></Annotation></Property>
      </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        html = schema_html(db, model, report)
    domain = html.split("Declared value lists</p>")[1].split("</details>")[0]
    assert "<code>Demo.Item/Status</code> · <code>Edm.String</code> (3)" in domain
    assert "String <code>&quot;&quot;</code>" in domain
    assert (
        report["allowed_value_domains"]["Demo.Item/Status"]["literals"][1]["description"]
        == "Available & ready"
    )
    assert "String <code>&quot;&lt;open&gt;&quot;</code> · Available &amp; ready" in domain
    assert report["allowed_value_domains"]["Demo.Item/Status"]["literals"][1][
        "qualified_descriptions"
    ] == {"Short": "<ready>", "Long": "Ready for use"}
    assert "<code>Short</code> · &lt;ready&gt;" in domain
    assert "<code>Long</code> · Ready for use" in domain
    assert "<li>Null</li>" in domain


def test_multi_select_report_query_resolves_each_selection(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/dataverse-choices"
    compile_recipe(example / "capture", tmp_path)
    page = Page((tmp_path / "schema.html").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript((tmp_path / "schema.sql").read_text(encoding="utf-8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf-8"))
        (query,) = [
            text for text in page.rows["Demo.apple", "uses"][1] if text.startswith("SELECT")
        ]
        result = db.execute(query, {"language": 1036})
        assert {
            (row["id"], row["selected_code"], row["captured_code"], row["label"]) for row in result
        } == {
            (1, "1", 1, "Tarte"),
            (1, "11", 11, None),
            (1, "9", None, None),
            (2, None, None, None),
            (3, None, None, None),
        }
        # Positions refer to the stored sequence, including repeated and untranslated codes.
        db.execute("UPDATE apple SET uses = '11, 1, 11, 9' WHERE id = 1")
        db.execute("PRAGMA reverse_unordered_selects = ON")
        rows = db.execute(query, {"language": 1036})
        assert [(r["id"], r["selection_index"], r["selected_code"], r["label"]) for r in rows] == [
            (1, 0, "11", None),
            (1, 1, "1", "Tarte"),
            (1, 2, "11", None),
            (1, 3, "9", None),
            (2, None, None, None),
            (3, None, None, None),
        ]
        english = db.execute(query, {"language": 1033})
        assert {(row["selected_code"], row["label"]) for row in english if row["id"] == 1} == {
            ("1", "Pie"),
            ("11", "Juice"),
            ("9", None),
        }
        # Older SQLite JSON decoders truncate escaped NULs. A malformed token
        # must retain its exact text and must never acquire a valid prefix's label.
        tokens = ["1\0bad", r"\u0000", "uNuU", "\0u", "1"]
        db.execute("UPDATE apple SET uses = ? WHERE id = 1", (",".join(tokens),))
        assert [
            (row["selected_code"], row["label"])
            for row in db.execute(query, {"language": 1033})
            if row["id"] == 1
        ] == [(token, None) for token in tokens[:-1]] + [("1", "Pie")]
        db.execute("UPDATE apple SET uses = '1x, 01, +1, 1.0, 1' WHERE id = 1")
        assert {
            (row["selected_code"], row["label"])
            for row in db.execute(query, {"language": 1033})
            if row["id"] == 1
        } == {("1x", None), ("01", None), ("+1", None), ("1.0", None), ("1", "Pie")}

        # Thousands of unused labels must not turn a handful of selections into a catalog scan.
        db.executemany(
            """INSERT INTO "@choice/values" (entity, property, value) VALUES ('Demo.apple','uses',?)""",
            ((value,) for value in range(100, 2100)),
        )
        db.executemany(
            """INSERT INTO "@choice/labels" VALUES ('Demo.apple','uses',?,1033,'Other')""",
            ((value,) for value in range(100, 2100)),
        )
        db.set_progress_handler(lambda: 1, 10000)
        assert len(db.execute(query, {"language": 1033}).fetchall()) == 7


def test_single_select_report_queries_keep_property_specific_labels(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "examples/dataverse-choices"
    compile_recipe(example / "capture", tmp_path)
    page = Page((tmp_path / "schema.html").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript((tmp_path / "schema.sql").read_text(encoding="utf-8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf-8"))
        db.execute("INSERT INTO apple(id, ripeness, color) VALUES (4, 99, 99)")
        for field, expected in (
            ("ripeness", [(1, 2, "Mûre"), (2, 7, None), (3, None, None), (4, 99, None)]),
            ("color", [(1, 2, "Rouge"), (2, 2, "Rouge"), (3, None, None), (4, 99, None)]),
        ):
            cell = page.rows["Demo.apple", field][1]
            assert {
                "@choice/values.value · INTEGER",
                "@choice/labels.language · INTEGER",
                "@choice/labels.label · TEXT",
            }.issubset(cell)
            (query,) = [text for text in cell if text.startswith("SELECT")]
            rows = db.execute(query, {"language": 1036})
            assert sorted(
                (r["id"], r["selected_code"], r["label"], r["captured_code"]) for r in rows
            ) == [(*row, None if row[1] == 99 else row[1]) for row in expected]


def test_inherited_choice_query_uses_the_subtypes_full_identity() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <EntityType Name="Fruit"><Key><PropertyRef Name="lot"/><PropertyRef Name="id"/></Key>
        <Property Name="id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="lot" Type="Edm.Int32" Nullable="false"/>
        <Property Name="uses" Type="Edm.String"/></EntityType>
      <EntityType Name="Apple" BaseType="Demo.Fruit"/>
      <EntityType Name="Gala" BaseType="Demo.Apple">
        <Property Name="Label" Type="Edm.String"/>
        <Property Name="Selected_Code" Type="Edm.String"/></EntityType>
      <EntityContainer Name="Api"><EntitySet Name="Fresh" EntityType="Demo.Fruit"/>
        <EntitySet Name="Stored" EntityType="Demo.Fruit"/></EntityContainer>
      </Schema></DataServices></Edmx>""")
    choices = {
        "Demo.Gala": {
            "uses": {
                "kind": "MultiSelectPicklist",
                "options": [{"value": 1, "labels": [{"language": 1033, "label": "Pie"}]}],
            }
        }
    }
    sql, report = compile_model(model, model.relationships(), choices=choices)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        db.execute("""INSERT INTO Fruit(id,lot,uses,"@set") VALUES
            (1,10,'1','Demo.Api/Fresh'),(1,10,'2','Demo.Api/Stored'),
            (1,20,'2,1','Demo.Api/Fresh'),(2,10,'1','Demo.Api/Fresh')""")
        db.execute("""INSERT INTO Apple(id,lot,"@set") VALUES
            (1,10,'Demo.Api/Fresh'),(1,20,'Demo.Api/Fresh'),(2,10,'Demo.Api/Fresh')""")
        db.execute("""INSERT INTO Gala(id,lot,"@set",Label,Selected_Code) VALUES
            (1,20,'Demo.Api/Fresh','Later lot','Batch B'),
            (1,10,'Demo.Api/Fresh','Orchard label','Batch A')""")
        page = Page(schema_html(db, model, report))
        (query,) = [text for text in page.rows["Demo.Gala", "uses"][1] if text.startswith("SELECT")]
        key = sorted(
            (col for col in db.execute("PRAGMA table_info(Gala)") if col["pk"]),
            key=lambda col: col["pk"],
        )
        assert {col["name"] for col in key} == {"lot", "id", "@set"}
        order = ", ".join([*(f'subtype1."{col["name"]}"' for col in key), "token.key"])
        assert query.endswith(f"ORDER BY {order};")
        assert [
            (
                r["lot"],
                r["id"],
                r["@set"],
                r["Selected_Code"],
                r["Label"],
                r["selected_code@2"],
                r["label@2"],
            )
            for r in db.execute(query, {"language": 1033})
        ] == [
            (10, 1, "Demo.Api/Fresh", "Batch A", "Orchard label", "1", "Pie"),
            (20, 1, "Demo.Api/Fresh", "Batch B", "Later lot", "2", None),
            (20, 1, "Demo.Api/Fresh", "Batch B", "Later lot", "1", "Pie"),
        ]


def test_collection_storage_guidance_follows_the_item_property() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <ComplexType Name="Line"><Property Name="Amount" Type="Edm.Decimal"/>
        <Property Name="Quantity" Type="Edm.Int32"/></ComplexType>
      <EntityType Name="Invoice"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Rates" Type="Collection(Edm.Decimal)" Nullable="false"/>
        <Property Name="Lines" Type="Collection(Demo.Line)" Nullable="false"/>
      </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, model.relationships())
    collections = {item["property"]: item for item in report["collections"]}
    assert set(collections["Rates"]["column_notes"]) == {"value"}
    assert set(collections["Lines"]["column_notes"]) == {"value/Amount"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        rows = Page(schema_html(db, model, report)).rows
    for source in ("Rates", "Lines[]/Amount"):
        assert "SQLite text ordering is lexical." in " ".join(rows["Demo.Invoice", source][1])
    for source in ("Lines", "Lines[]/Quantity"):
        assert "SQLite text ordering is lexical." not in " ".join(rows["Demo.Invoice", source][1])


def test_catalog_has_actual_source_properties_and_bidirectional_navigation() -> None:
    root = Path(__file__).resolve().parents[2]
    page = render((root / "examples/catalog-v4/metadata.edmx").read_bytes())
    rows = page.rows
    assert rows["Example.Item", "Id"][1][:2] == ["Record.Id · TEXT", "Item.Id · TEXT"]
    amount = " ".join(rows["Example.Item", "Amount"][1])
    assert "Item.Amount · TEXT" in amount
    assert "odatasql.edm.Decimal.to_sql()" in amount
    assert "register_decimal_operations(connection)" in amount
    assert "COLLATE ODATA_DECIMAL" in amount
    assert "SQLite text ordering is lexical." in amount
    assert "SQLite text ordering is lexical." not in " ".join(rows["Example.Item", "Id"][1])
    assert rows["Example.Item", "Details/Label"][1] == ["Item.Details__Label · TEXT"]
    assert "Item__Tags.value · TEXT" in rows["Example.Item", "Tags"][1]
    assert rows["Example.Item", "Purchases"][1] == rows["Example.Purchase", "Item"][1]
    assert "Nullable=false" in rows["Example.Purchase", "Item"][0][0]
    assert ("Example.Item", "Details/@present") not in rows
    assert rows["Example.Service", "Items"][1] == ["Record", "Item"]
    purchases = rows["Example.Service", "Purchases"][1]
    assert "Purchase.@set · TEXT" in purchases
    assert "Set @set to Example.Service/Purchases." in purchases
    singleton = rows["Example.Service", "CurrentPurchase"][1]
    assert "non-nullable" in rows["Example.Service", "CurrentPurchase"][0][0]
    assert "explicit null" not in " ".join(singleton)
    assert "Purchase.@set · TEXT" in singleton
    assert "existing entity's @set" in " ".join(singleton)
    assert (
        "@singleton/Example.Service/CurrentPurchase.target_Id · INTEGER"
        in rows["Example.Service", "CurrentPurchase"][1]
    )

    legacy = render((root / "examples/catalog-v3/metadata.edmx").read_bytes())
    assert "Multiplicity=*" in legacy.rows["Example.Item", "Purchases"][0][0]
    assert "Multiplicity=1" in legacy.rows["Example.Purchase", "Item"][0][0]
    assert "Purchase.ItemId · INTEGER" in legacy.rows["Example.Item", "Purchases"][1]
    ends, columns = legacy.rows["Example.Archive", "Example.Archive"]
    assert "Source (Example.Purchase, 1) ↔ Copy (Example.Purchase, 0..1)" in ends[0]
    assert columns == ["Purchase.Example.Archive_Id · INTEGER", "Purchase.Id · INTEGER"]


def test_flags_collection_links_storage_and_name_lookup() -> None:
    page = render("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Files" Alias="F">
        <EnumType Name="Permission" IsFlags="true" UnderlyingType="Edm.Byte"><Member Name="Read" Value="1"/>
          <Member Name="Write" Value="2"/></EnumType>
        <EntityType Name="File"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="DefaultPermission" Type="F.Permission"/>
          <Property Name="Permissions" Type="Collection(F.Permission)" Nullable="false"/>
        </EntityType></Schema></DataServices></Edmx>""")
    for field in ("Permissions", "DefaultPermission"):
        assert "Underlying type Edm.Byte" in " ".join(page.rows["Files.File", field][0])
    storage = page.rows["Files.File", "Permissions"][1]
    assert "File__Permissions.value · INTEGER" in storage
    for column in ("name", "value", "is_canonical"):
        assert f"@enum/Files.Permission.{column}" in storage
    assert "bitwise OR" in " ".join(storage)
    description, locations = page.rows["Files.Permission", "Files.Permission"]
    assert description == ["Flags enumeration · Edm.Byte"]
    assert "File__Permissions.value · INTEGER" in locations


def test_enum_query_resolves_one_name_per_stored_collection_item() -> None:
    """Keep unknown and null items and choose the first declared name for aliases."""
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Files">
        <EnumType Name="Permission" IsFlags="true"><Member Name="Read" Value="1"/>
          <Member Name="View" Value="1"/><Member Name="Write" Value="2"/></EnumType>
        <EntityType Name="File"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Permissions" Type="Collection(Files.Permission)" Nullable="true"/>
        </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        db.execute("INSERT INTO File VALUES (1)")
        db.executemany("INSERT INTO File__Permissions VALUES (1,?,?)", enumerate([1, 2, 3, None]))
        (query,) = Page(schema_html(db, model, report)).queries
        assert sorted(
            (row["ordinal"], row["value"], row["enum_name"]) for row in db.execute(query)
        ) == [
            (0, 1, "Read"),
            (1, 2, "Write"),
            (2, 3, None),
            (3, None, None),
        ]


def test_enum_lookup_keeps_source_columns_and_identifies_each_selected_code() -> None:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <EnumType Name="Color"><Member Name="Red" Value="1"/><Member Name="Blue" Value="2"/></EnumType>
      <EntityType Name="Pair"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="First" Type="Demo.Color"/><Property Name="Second" Type="Demo.Color"/>
        <Property Name="Enum_Name" Type="Edm.String"/><Property Name="Selected_Code" Type="Edm.String"/>
      </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        db.execute("INSERT INTO Pair VALUES (7,1,2,'source name','source code')")
        queries = Page(schema_html(db, model, report)).queries
        rows = [db.execute(query).fetchone() for query in queries]
        assert {(r["selected_code@2"], r["enum_name@2"]) for r in rows} == {(1, "Red"), (2, "Blue")}
        assert all(
            (r["Id"], r["Selected_Code"], r["Enum_Name"]) == (7, "source code", "source name")
            for r in rows
        )


def test_large_enum_lookup_avoids_scanning_every_member_per_record() -> None:
    """A value lookup should remain practical as both the enum and entity set grow."""
    members = "".join(f'<Member Name="Code{i}" Value="{i}"/>' for i in range(500))
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
      <EnumType Name="Code">{members}</EnumType>
      <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Code" Type="Demo.Code"/>
      </EntityType></Schema></DataServices></Edmx>""")
    sql, report = compile_model(model, [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        db.executemany("INSERT INTO Entry VALUES (?,?)", ((i, i % 500) for i in range(2000)))
        (query,) = Page(schema_html(db, model, report)).queries
        db.set_progress_handler(lambda: 1, 500_000)
        assert {row["Id"]: row["enum_name"] for row in db.execute(query)} == {
            i: f"Code{i % 500}" for i in range(2000)
        }


def test_empty_legacy_enum_maps_to_its_view_and_integer_storage() -> None:
    page = render("""<Edmx xmlns="http://schemas.microsoft.com/ado/2007/06/edmx"><DataServices>
      <Schema xmlns="http://schemas.microsoft.com/ado/2009/11/edm" Namespace="Old">
        <EnumType Name="Code" UnderlyingType="Edm.Byte"/>
        <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Code" Type="Old.Code"/></EntityType>
      </Schema></DataServices></Edmx>""")
    description, storage = page.rows["Old.Code", "Old.Code"]
    assert description == ["Enumeration · Edm.Byte"]
    assert storage == [
        "@enum/Old.Code",
        "Entry.Code · INTEGER",
        "This declaration has no named members.",
    ]


def test_keyless_singleton_links_local_identity_on_each_write_table() -> None:
    page = render("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Fleet">
        <EntityType Name="Device"><Property Name="Name" Type="Edm.String"/></EntityType>
        <EntityType Name="Sensor" BaseType="Fleet.Device"/>
        <EntityContainer Name="Service"><Singleton Name="Current" Type="Fleet.Sensor" Nullable="true"/></EntityContainer>
      </Schema></DataServices></Edmx>""")
    for row in (("Fleet.Sensor", "Fleet.Sensor"), ("Fleet.Service", "Current")):
        storage = page.rows[row][1]
        assert "Device.@id · TEXT" in storage and "Sensor.@id · TEXT" in storage
        assert "stable, nonempty text identifier" in " ".join(storage)
    source, target = page.rows["Fleet.Service", "Current"]
    assert source == ["Singleton · Fleet.Sensor · nullable"]
    assert "@singleton/Fleet.Service/Current.@slot · INTEGER" in target
    assert "not been loaded" in " ".join(target)
    assert "all target columns null" in " ".join(target)
    assert (
        "@singleton/Fleet.Service/Current.target_@id · TEXT"
        in page.rows["Fleet.Service", "Current"][1]
    )


def test_sets_sharing_a_derived_type_link_each_write_table_to_their_own_origin() -> None:
    root = Path(__file__).resolve().parents[2]
    xml = (root / "examples/catalog-v4/metadata.edmx").read_text(encoding="utf8")
    xml = xml.replace(
        "<e:Singleton", '<e:EntitySet Name="ArchivedItems" EntityType="E.Item"/><e:Singleton'
    )
    rows = render(xml).rows
    for name in ("Items", "ArchivedItems"):
        storage = rows["Example.Service", name][1]
        assert storage == [
            "Record",
            "Item",
            "Record.@set · TEXT",
            "Item.@set · TEXT",
            f"Set @set to Example.Service/{name}.",
        ]


def test_legacy_association_without_navigation_links_to_both_bridge_columns() -> None:
    root = Path(__file__).resolve().parents[2]
    xml = (root / "examples/catalog-v3/metadata.edmx").read_text(encoding="utf8")
    xml = xml.replace(
        'Role="Source" Type="E.Purchase" Multiplicity="1"',
        'Role="Source" Type="E.Purchase" Multiplicity="*"',
    )
    xml = xml.replace('Multiplicity="0..1"', 'Multiplicity="*"')
    ends, columns = render(xml).rows["Example.Archive", "Example.Archive"]
    assert "Source (Example.Purchase, *) ↔ Copy (Example.Purchase, *)" in ends[0]
    assert len(columns) == 2
    assert any(".source_Id" in column for column in columns)
    assert any(".target_Id" in column for column in columns)


def test_constraint_warnings_follow_each_occurrence_of_the_declaring_navigation() -> None:
    page = render(
        """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
    <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Shop">
      <EntityType Name="Store"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <Property Name="Contact" Type="Shop.Contact"/>
        <Property Name="ManagerId" Type="Edm.Int32"/>
        <NavigationProperty Name="Manager" Type="Shop.Store" Nullable="false">
          <ReferentialConstraint Property="ManagerId" ReferencedProperty="Id"/>
        </NavigationProperty>
      </EntityType>
      <ComplexType Name="Contact"><Property Name="StoreId" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Manager" Type="Shop.Store">
          <ReferentialConstraint Property="StoreId" ReferencedProperty="Id"/>
        </NavigationProperty>
      </ComplexType>
    </Schema></DataServices></Edmx>"""
    )
    direct = " ".join(page.rows["Shop.Store", "Manager"][1])
    nested = " ".join(page.rows["Shop.Store", "Contact/Manager"][1])
    assert "ManagerId must be non-nullable for its constraint on Id" in direct
    assert "StoreId must be nullable for its constraint on Id" in nested
    assert "StoreId must" not in direct and "ManagerId must" not in nested


def test_nested_key_alias_and_case_collisions_use_the_allocated_column_names() -> None:
    xml = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
    <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Places">
      <ComplexType Name="Address"><Property Name="Code" Type="Edm.String" Nullable="false"/>
        <Property Name="Label" Type="Edm.String"/></ComplexType>
      <EntityType Name="Site"><Key><PropertyRef Name="Home/Code" Alias="Zone"/></Key>
        <Property Name="Home" Type="Places.Address" Nullable="false"/>
        <Property Name="Home__Label" Type="Edm.String"/><Property Name="home__label" Type="Edm.Int32"/>
      </EntityType></Schema></DataServices></Edmx>"""
    page = render(xml)
    stored = page.rows
    assert stored["Places.Site", "Home/Code"][1] == ["Site.Zone · TEXT"]
    labels = [
        stored["Places.Site", key][1][0] for key in ("Home/Label", "Home__Label", "home__label")
    ]
    assert len({entry.split(" · ")[0].lower() for entry in labels}) == 3


def test_nested_collections_recursive_members_spatial_projections_and_bridge() -> None:
    xml = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
    <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Archive">
      <ComplexType Name="Node" OpenType="true"><Property Name="Title" Type="Edm.String" DefaultValue="&lt;tag&gt; &amp; notes"/>
        <Property Name="Children" Type="Collection(Archive.Node)">
          <Annotation Term="Org.OData.Core.V1.Ordered"/></Property>
        <Property Name="Codes" Type="Collection(Edm.Int32)"/></ComplexType>
      <EntityType Name="Book" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
        <Property Name="Id" Type="Edm.Int32" Nullable="false"/><Property Name="Pages" Type="Collection(Archive.Node)">
          <Annotation Term="Org.OData.Core.V1.Ordered"/></Property>
        <NavigationProperty Name="Authors" Type="Collection(Archive.Person)" Partner="Books"/></EntityType>
      <EntityType Name="Person"><Key><PropertyRef Name="Id"/></Key><Property Name="Id" Type="Edm.Int32" Nullable="false"/>
        <NavigationProperty Name="Books" Type="Collection(Archive.Book)" Partner="Authors"/></EntityType>
      <ComplexType Name="Unused"><Property Name="Description" Type="Edm.String" Unicode="false" MaxLength="12"/></ComplexType>
    </Schema></DataServices></Edmx>"""
    page = render(
        xml, [("Archive.Book", "Place", "Edm.GeographyPoint"), ("Archive.Node", "Rank", "Edm.Byte")]
    )
    rows = page.rows
    assert "DefaultValue=<tag> & notes" in rows["Archive.Book", "Pages[]/Title"][0][0]
    assert "Book__Pages.value__Title · TEXT" in rows["Archive.Book", "Pages[]/Title"][1]
    recursive = rows["Archive.Book", "Pages[]/Children"][1]
    pages = rows["Archive.Book", "Pages"][1]
    guidance = " ".join(pages)
    assert "@parent = 0 and an empty @member" in guidance
    assert "larger @node than its parent" in guidance
    assert "ordinal for the item's position among siblings" in guidance
    for name in ("@index", "@index_from_end"):
        assert f"@ordered/Book__Pages.{name}" in pages
        assert f"@ordered/Book__Pages/Children.{name}" in recursive
        assert f"@ordered/Book__Pages.{name}" not in recursive
    codes = rows["Archive.Book", "Pages[]/Codes"][1]
    assert not any("@ordered/" in text for text in codes)
    assert "Collection rows require Book__Pages.value__present = 1." in " ".join(codes)
    assert "Book__Pages.value__present · INTEGER" in codes
    assert "Book__Pages__value__Codes.owner_present · INTEGER" in codes
    assert "Book__Pages.@parent · INTEGER" in recursive
    assert "Book__Pages.ordinal · INTEGER" in recursive
    assert "Book__Pages.value__Rank · INTEGER" in recursive
    assert "Book__Pages.value__Rank · INTEGER" in rows["Archive.Book", "Pages[]/Rank"][1]
    assert "Book__Pages.value__Title · TEXT" in recursive
    assert any(t.endswith(".value · INTEGER") for t in rows["Archive.Book", "Pages[]/Codes"][1])
    later = rows["Archive.Book · projected properties", "Place"][1]
    assert "Book.Place__X · ANY" in later and "Book.Place__Y · ANY" in later
    assert "No storage location" in rows["Archive.Unused", "Description"][1][0]
    assert "MaxLength=12 · Unicode=false" in rows["Archive.Unused", "Description"][0][0]
    bridge = rows["Archive.Book", "Authors"][1]
    assert bridge == rows["Archive.Person", "Books"][1]
    assert any(".source_Id" in t for t in bridge) and any(".target_Id" in t for t in bridge)
    for path in ("Pages", "Pages[]/Codes", "Pages[]/Children"):
        assert "item nullability is unspecified" in " ".join(rows["Archive.Book", path][1])
    assert "Metadata warning" not in " ".join(bridge)
    changed = render(xml.replace('Partner="Books"', 'Partner="Books" Nullable="false"'))
    assert "Nullable=false does not apply" in " ".join(changed.rows["Archive.Book", "Authors"][1])
    assert "Metadata warning" not in " ".join(changed.rows["Archive.Person", "Books"][1])


@pytest.mark.parametrize("root_ordered", ["true", "false"])
def test_recursive_order_links_are_labeled_by_parent_depth(root_ordered: str) -> None:
    """An override on root children must preserve visibility of deeper positional views."""
    page = render(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Demo">
        <ComplexType Name="Node"><Property Name="Children" Type="Collection(Demo.Node)">
          <Annotation Term="Org.OData.Core.V1.Ordered"/></Property></ComplexType>
        <EntityType Name="Tree"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Roots" Type="Collection(Demo.Node)"/></EntityType>
        <Annotations Target="Demo.Tree/Roots/Children">
          <Annotation Term="Org.OData.Core.V1.Ordered" Bool="{root_ordered}"/></Annotations>
      </Schema></DataServices></Edmx>""")
    roots = page.rows["Demo.Tree", "Roots[]/Children (children of root items)"][1]
    deeper = page.rows["Demo.Tree", "Roots[]/Children (children of deeper items)"][1]
    for column in ("@index", "@index_from_end"):
        view = "@ordered/Tree__Roots/Children"
        assert (f"{view}/@root.{column}" in roots) == (root_ordered == "true")
        assert f"{view}.{column}" in deeper
        assert f"{view}/@root.{column}" not in deeper and f"{view}.{column}" not in roots
    assert ("no stable ordering" in " ".join(roots)) == (root_ordered == "false")


def test_open_members_are_mapped_at_each_entity_path() -> None:
    """Trace projected members through inline, collection, inherited, and projected parents."""
    xml = """<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01"><DataServices>
      <Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Survey" Alias="S">
        <ComplexType Name="Detail" OpenType="true"><Property Name="Label" Type="Edm.String"/></ComplexType>
        <ComplexType Name="Unused" OpenType="true"/>
        <TypeDefinition Name="Price" UnderlyingType="Edm.Decimal" Scale="variable"/>
        <EntityType Name="Form" OpenType="true"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Header" Type="S.Detail"/>
          <Property Name="Rows" Type="Collection(S.Detail)" Nullable="false"/>
          <Property Name="Header__Score" Type="Edm.String"/>
        </EntityType>
        <EntityType Name="Draft" BaseType="S.Form"/>
      </Schema></DataServices></Edmx>"""
    projections = [
        ("Survey.Detail", "Score", "Edm.Byte"),
        ("Survey.Detail", "Tags", "Collection(Edm.String)"),
        ("Survey.Form", "Extras", "Collection(Survey.Detail)"),
        ("Survey.Draft", "Revision", "Edm.Int32"),
        ("Survey.Unused", "Count", "Edm.Int32"),
        ("Survey.Detail", "Prices", "Collection(Survey.Price)"),
    ]
    rows = render(xml, projections).rows
    for entity in ("Survey.Form", "Survey.Draft"):
        assert rows[entity, "Header/Score"][1][:2] == [
            "Form.@specified/Header/Score · INTEGER",
            "Form.Header__Score__2 · INTEGER",
        ]
        assert rows[entity, "Header__Score"][1][0] == "Form.Header__Score · TEXT"
        assert "Form__Rows.value__Score · INTEGER" in rows[entity, "Rows[]/Score"][1]
        assert "Form__Extras.value__Score · INTEGER" in rows[entity, "Extras[]/Score"][1]
        assert "Form__Extras.value__Label · TEXT" in rows[entity, "Extras[]/Label"][1]
        for path, child in (
            ("Header/Tags", "Form__Header__Tags"),
            ("Rows[]/Tags", "Form__Rows__value__Tags"),
            ("Extras[]/Tags", "Form__Extras__value__Tags"),
        ):
            assert child + ".value · TEXT" in rows[entity, path][1]
    assert ("Survey.Form", "Revision") not in rows
    assert "Draft.Revision · INTEGER" in rows["Survey.Draft", "Revision"][1]
    for group, path in (
        ("Survey.Draft", "Header/Prices"),
        ("Survey.Form", "Rows[]/Prices"),
        ("Survey.Detail · projected properties", "Prices"),
    ):
        description = " ".join(rows[group, path][0])
        assert "Collection(Survey.Price)" in description
        assert "Underlying type Edm.Decimal" in description
        assert "Scale=variable" in description
    summary = rows["Survey.Detail · projected properties", "Score"][1]
    assert all(
        column in summary
        for column in (
            "Form.Header__Score__2 · INTEGER",
            "Form__Rows.value__Score · INTEGER",
            "Form__Extras.value__Score · INTEGER",
        )
    )
    assert "No stored instance" in rows["Survey.Unused · projected properties", "Count"][1][0]


@pytest.mark.parametrize(
    ("kind", "column", "result_column"),
    [("State", "default_status", "default_status"), ("Status", "state", "status_state")],
)
def test_choice_query_preserves_related_codes_without_a_translation(
    kind: str, column: str, result_column: str
) -> None:
    """Resolve related codes independently of the requested translation."""
    example = Path(__file__).resolve().parents[2] / "examples/dataverse-choices/capture"
    model = Model((example / "raw/metadata.xml").read_bytes())
    options = [
        {"value": 10, column: 0, "labels": []},
        {"value": 20, column: 1, "labels": [{"language": 1033, "label": "Archived"}]},
    ]
    choices = {"Demo.apple": {"ripeness": {"kind": kind, "options": options}}}
    sql, report = compile_model(model, model.relationships(), choices=choices)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(sql)
        db.executemany("INSERT INTO apple(id,ripeness) VALUES (?,?)", enumerate([10, 20, 99, None]))
        page = Page(schema_html(db, model, report))
        (query,) = [
            text for text in page.rows["Demo.apple", "ripeness"][1] if text.startswith("SELECT")
        ]
        rows = db.execute(query, {"language": 1033})
        assert sorted((row["id"], row["label"], row[result_column]) for row in rows) == [
            (0, None, 0),
            (1, "Archived", 1),
            (2, None, None),
            (3, None, None),
        ]


def test_generated_traversal_reads_each_outline_in_sibling_order(tmp_path: Path) -> None:
    """Extract the HTML query and run it over owners with overlapping node IDs."""
    example = Path(__file__).resolve().parents[2] / "examples/recursive-outline"
    metadata = tmp_path / "outline.edmx"
    metadata.write_text(
        (example / "metadata.edmx")
        .read_text(encoding="utf8")
        .replace(
            '<Property Name="Title"',
            '<Property Name="Attachment" Type="Edm.Binary"/><Property Name="Title"',
        ),
        encoding="utf8",
    )
    output = tmp_path / "recipe"
    compile_recipe(metadata, output)
    (query,) = Page((output / "schema.html").read_text(encoding="utf8")).queries
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript((output / "schema.sql").read_text(encoding="utf8"))
        db.executescript((example / "rows.sql").read_text(encoding="utf8"))
        attachment = bytes(range(256)) * 256
        db.execute(
            """UPDATE Outline__Sections SET value__Attachment=?
               WHERE owner__Locale='en' AND "@node"=4""",
            (attachment,),
        )
        rows = db.execute(query).fetchall()
        assert [
            row["value__Attachment"] for row in rows if row["value__Attachment"] is not None
        ] == [attachment]
        assert [(row["owner__Locale"], row["depth"], row["value__Title"]) for row in rows] == [
            ("en", 0, "Getting started"),
            ("en", 1, "Install"),
            ("en", 2, "Requirements"),
            ("en", 1, "Run"),
            ("en", 0, "Reference"),
            ("fr", 0, "Installation"),
            ("fr", 1, "Prérequis"),
        ]
