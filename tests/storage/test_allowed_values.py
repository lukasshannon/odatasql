"""Exercise OData allowed-value lists through generated stock SQLite tables."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from odatasql.sqlite import MappingReport, SQLiteValue
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


def metadata(properties: str, *, types: str = "", annotations: str = "", refs: str = "") -> str:
    return f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">{refs}
    <Reference Uri="vocab.xml"><Include Namespace="Org.OData.Validation.V1" Alias="V"/></Reference>
    <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Map" Alias="M">
      {types}<EntityType Name="Site"><Key><PropertyRef Name="Id"/></Key>
      <Property Name="Id" Type="Edm.Int32" Nullable="false"/>{properties}</EntityType>
      {annotations}</Schema></DataServices></Edmx>"""


def recipe(
    xml: str | bytes, *, references: Mapping[str, str | bytes] | None = None
) -> tuple[str, MappingReport]:
    model = Model(xml, references=references)
    return compile_model(model, model.relationships())


def allowed(*expressions: str, qualifier: str = "") -> str:
    items = []
    for value in expressions:
        prop = (
            f'<PropertyValue Property="Value">{value}</PropertyValue>'
            if value.startswith("<")
            else (f'<PropertyValue Property="Value" {value}/>' if value else "")
        )
        items.append(f"<Record>{prop}</Record>")
    return f'<Annotation Term="V.AllowedValues"{qualifier}><Collection>{"".join(items)}</Collection></Annotation>'


@pytest.mark.parametrize(
    ("typ", "facets", "expressions", "good", "bad"),
    [
        (
            "String",
            "",
            ['String="a\'b"', "<String> </String>", 'String=""'],
            ["a'b", " ", ""],
            [None, "A'B"],
        ),
        ("Int16", "", ['Int="+000003"', "<Int>-2</Int>"], [3, -2], [None, 2]),
        ("Boolean", "", ["<Bool>false</Bool>", "<Null/>"], [None, 0], [1]),
        ("Binary", "", ['Binary="_w"', "<Binary/>"], [b"\xff", b""], [None, b"\x00"]),
        (
            "Guid",
            "",
            ['Guid="21EC2020-3AEA-1069-A2DD-08002B30309D"'],
            ["21ec2020-3aea-1069-a2dd-08002b30309d"],
            [None, "00000000-0000-0000-0000-000000000000"],
        ),
        (
            "Double",
            "",
            ['Float="-0"', 'Float="INF"', 'Float="-INF"'],
            [0, "-0", "INF", float("inf"), "-INF", float("-inf")],
            [None, "NaN", 3],
        ),
        (
            "Decimal",
            'Scale="variable"',
            ['Decimal="12345678901234567890.12"', 'Decimal="-0.0"'],
            ["00012345678901234567890.1200", "-00.00", "0"],
            [None, "12345678901234567890.12000001", "1"],
        ),
        (
            "Decimal",
            'Scale="floating"',
            ['Decimal="-1.20"', 'Decimal="INF"'],
            ["-001.200", "INF"],
            ["1.2", "NaN"],
        ),
        ("Date", "", ['Date="0000-01-01"'], ["-0000-01-01", "0000-01-01"], ["0000-01-02"]),
        (
            "TimeOfDay",
            'Precision="12"',
            ['TimeOfDay="00:30"', 'TimeOfDay="01:30:00.000000000001"'],
            ["00:30", "00:30:00", "00:30:00.000000", "01:30:00.000000000001"],
            ["01:30", "01:30:00.000000000002"],
        ),
        (
            "DateTimeOffset",
            'Precision="12"',
            ['DateTimeOffset="2000-03-01T00:15:20.100000000001+00:30"', "<Null/>"],
            [None, "2000-02-29t23:45:20.100000000001z", "2000-03-01T13:45:20.100000000001+14:00"],
            ["2000-02-29T23:45:20.100000000002Z", "2000-03-01T00:15:20.100000000001Z"],
        ),
        (
            "DateTimeOffset",
            "",
            ["<DateTimeOffset>0000-01-01T00:00:00Z</DateTimeOffset>"],
            ["-0000-01-01T00:00-00:00", "-0001-12-31t10:00-14:00", "0000-01-01T14:00+14:00"],
            ["-0001-12-31T10:00-13:59", None],
        ),
        (
            "Duration",
            'Precision="12"',
            ['Duration="P1DT2H3M4.005S"', "<Duration> -PT.5S </Duration>", "<Null/>"],
            [None, "+pt26h3m4.005000s", "PT93784.005S", "-PT00.500S"],
            ["PT93784.005000000001S", "-PT93784.005S", "PT0.5S"],
        ),
        (
            "Duration",
            "",
            ['Duration="-PT0.S"', 'Duration="PT1.000000000000000000000S"'],
            ["P0DT0H", "-PT0S", "+PT01S"],
            ["PT2S", None],
        ),
        (
            "Duration",
            'Precision="12"',
            ['Duration="PT0.0000000000001S"'],
            [],
            ["PT0S", "PT0.000000000001S", None],
        ),
        ("Duration", "", [""], [None], ["PT0S"]),
        ("Duration", "", [], [], [None, "PT0S"]),
        ("String", "", [""], [None], ["", "null"]),
        ("String", "", [], [], [None, ""]),
    ],
)
def test_domain_on_inserts_and_updates(
    typ: str, facets: str, expressions: list[str], good: list[SQLiteValue], bad: list[SQLiteValue]
) -> None:
    rules = allowed(*expressions)
    sql, report = recipe(
        metadata(f'<Property Name="Value" Type="Edm.{typ}" {facets}>{rules}</Property>')
    )
    assert report["allowed_values"] == [
        {"target": "Map.Site/Value", "table": "Site", "column": "Value"}
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(sql)
        for i, value in enumerate(good):
            db.execute("INSERT INTO Site VALUES(?,?)", (i, value))
        for value in bad:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Site VALUES(100,?)", (value,))
            if good:
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute("UPDATE Site SET Value=? WHERE Id=0", (value,))


def test_carriage_return_in_allowed_value_and_default_survives_text_mode_sql(
    tmp_path: Path,
) -> None:
    domain = allowed('String="a&#13;b"', "<Null/>")
    sql, _ = recipe(
        metadata(
            f'<Property Name="Value" Type="Edm.String" DefaultValue="a&#13;b">{domain}</Property>'
        )
    )
    path = tmp_path / "schema.sql"
    path.write_bytes(sql.encode("utf-8"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(path.read_text(encoding="utf-8"))
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        assert db.execute("SELECT Value FROM Site").fetchone() == ("a\rb",)
        db.execute("UPDATE Site SET Value=NULL")
        db.execute("UPDATE Site SET Value=?", ("a\rb",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Value=?", ("a\nb",))


def test_timestamp_domain_at_every_minute_offset() -> None:
    utc = datetime(2000, 2, 29, 12, 0, 10, tzinfo=timezone.utc)
    rules = allowed('DateTimeOffset="2000-02-29T12:00:10.120000000000Z"')
    sql, _ = recipe(
        metadata(f'<Property Name="At" Type="Edm.DateTimeOffset" Precision="12">{rules}</Property>')
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(sql)
        for offset in range(-840, 841):
            local = utc.astimezone(timezone(timedelta(minutes=offset))).isoformat()
            value = local[:-6] + ".12" + local[-6:]
            db.execute("INSERT INTO Site VALUES(?,?)", (offset, value))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(
                    "UPDATE Site SET At=? WHERE Id=?",
                    (value.replace(".12", ".120000000001"), offset),
                )
        assert db.execute("SELECT count(DISTINCT At) FROM Site").fetchone() == (1681,)


def test_named_timestamp_domain_checks_defaults_and_preserves_collection_values() -> None:
    rules = allowed(
        'DateTimeOffset="1900-03-01T00:01:10.10Z"', 'DateTimeOffset="1900-03-01T00:02:11.11Z"'
    )
    types = f'<TypeDefinition Name="Stamp" UnderlyingType="Edm.DateTimeOffset" Precision="12">{rules}</TypeDefinition>'
    properties = (
        '<Property Name="At" Type="M.Stamp" DefaultValue="1900-02-28T23:01:10.100-01:00"/>'
        '<Property Name="History" Type="Collection(M.Stamp)" Nullable="false"/>'
    )
    ddl, report = recipe(metadata(properties, types=types))
    assert {(r["table"], r["column"]) for r in report["allowed_values"]} == {
        ("Site", "At"),
        ("Site__History", "value"),
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(ddl)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        assert db.execute("SELECT At FROM Site").fetchone() == ("1900-02-28T23:01:10.100-01:00",)
        db.execute("INSERT INTO Site__History VALUES (1,0,'1900-03-01T14:02:11.11+14:00')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site__History SET value='1900-03-01T00:01:11.11Z'")
    with pytest.raises(ValueError, match="DefaultValue violates"):
        recipe(metadata(properties.replace("23:01:10.100", "23:01:10.101"), types=types))


def test_timestamp_domain_crosses_an_arbitrarily_long_year() -> None:
    year = "9" * 4400
    next_year = "1" + "0" * 4400
    rules = allowed(f'DateTimeOffset="{year}-12-31T23:59:00Z"')
    sql, _ = recipe(metadata(f'<Property Name="At" Type="Edm.DateTimeOffset">{rules}</Property>'))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        local = next_year + "-01-01T00:00+00:01"
        db.execute("INSERT INTO Site VALUES(1,?)", (local,))
        assert db.execute("SELECT At FROM Site").fetchone() == (local,)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET At=?", (local[:-2] + "02",))


@pytest.mark.parametrize(
    "bad",
    [
        "2024-01-01T00:00Z",
        "2024-01-01t00:00:00Z",
        "2024-01-01T00:00:00z",
        "2023-02-29T12:00:00Z",
        "2024-01-01T00:00:00+14:01",
        "2024-01-01T00:00:00",
    ],
)
def test_timestamp_constants_require_csdl_expression_syntax(bad: list[SQLiteValue]) -> None:
    with pytest.raises(ValueError, match="Map.Site/At: invalid AllowedValues"):
        recipe(
            metadata(
                '<Property Name="At" Type="Edm.DateTimeOffset">'
                + allowed(f'DateTimeOffset="{bad}"')
                + "</Property>"
            )
        )


@pytest.mark.parametrize("width", [1, 11, 12, 13, 23, 24, 25, 73])
def test_duration_membership_carries_across_integer_blocks(width: int) -> None:
    n = 10**width - 1
    seconds = ((n * 24 + n) * 60 + n) * 60 + n
    span = f"-P{n}DT{n}H{n}M{n}.000000000001S"
    rules = allowed(f'Duration="-PT{seconds}.000000000001S"')
    sql, _ = recipe(
        metadata(f'<Property Name="Age" Type="Edm.Duration" Precision="12">{rules}</Property>')
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,?)", (span,))
        for wrong in (
            span[1:],
            span.replace(f"{n}M", f"{n - 1}M"),
            span.replace(".000000000001", ".000000000002"),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site SET Age=?", (wrong,))
        assert db.execute("SELECT Age FROM Site").fetchone() == (span,)


def test_duration_violation_rolls_back_the_entire_sql_statement() -> None:
    domain = allowed('Duration="PT1H"')
    sql, _ = recipe(metadata(f'<Property Name="Delay" Type="Edm.Duration">{domain}</Property>'))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        with pytest.raises(sqlite3.IntegrityError, match="AllowedValues"):
            db.execute("INSERT INTO Site VALUES (1,'PT60M'), (2,'PT3599S')")
        assert db.execute("SELECT count(*) FROM Site").fetchone() == (0,)
        db.execute("INSERT INTO Site VALUES (1,'PT1H'), (2,'PT1H')")
        with pytest.raises(sqlite3.IntegrityError, match="AllowedValues"):
            db.execute("UPDATE Site SET Delay=CASE Id WHEN 1 THEN 'PT3600S' ELSE 'PT0S' END")
        assert db.execute("SELECT Delay FROM Site ORDER BY Id").fetchall() == [("PT1H",), ("PT1H",)]


def test_duration_membership_beyond_python_int_string_limit() -> None:
    days = "1" + "0" * 4500
    seconds = "864" + "0" * 4502
    rules = allowed(f'Duration="P{days}D"')
    sql, _ = recipe(metadata(f'<Property Name="Age" Type="Edm.Duration">{rules}</Property>'))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,?)", ("PT" + seconds + "S",))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Age=?", ("PT" + seconds[:-1] + "1S",))


def test_duration_lists_intersect_for_defaults_nested_values_and_collection_items() -> None:
    types = (
        '<TypeDefinition Name="Interval" UnderlyingType="Edm.Duration">'
        + allowed('Duration="P1D"', 'Duration="P2D"')
        + "</TypeDefinition>"
        '<ComplexType Name="Window"><Property Name="Delay" Type="M.Interval" DefaultValue="PT24H">'
        + allowed('Duration="PT1440M"')
        + "</Property></ComplexType>"
    )
    props = '<Property Name="Info" Type="M.Window"/><Property Name="History" Type="Collection(M.Interval)" Nullable="true"/>'
    sql, report = recipe(metadata(props, types=types))
    assert {r["target"] for r in report["allowed_values"]} == {"Map.Interval", "Map.Window/Delay"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Info__present=1")
        db.execute("UPDATE Site SET Info__present=1,Info__Delay='PT86400S'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Info__Delay='P2D'")
        db.execute("INSERT INTO Site__History VALUES(1,0,'PT48H')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site__History SET value='P3D'")
    with pytest.raises(ValueError, match="DefaultValue violates"):
        recipe(metadata(props, types=types.replace('DefaultValue="PT24H"', 'DefaultValue="PT48H"')))


@pytest.mark.parametrize(
    "value", ["+PT1S", "pt1s", "P1Y", "P1M", "P", "P1DT", "PT.S", "PT1..0S", "PT1e1S"]
)
def test_duration_expression_requires_xml_schema_day_time_syntax(value: str) -> None:
    with pytest.raises(ValueError, match="Map.Site/Age: invalid AllowedValues"):
        recipe(
            metadata(
                '<Property Name="Age" Type="Edm.Duration">'
                + allowed(f'Duration="{value}"')
                + "</Property>"
            )
        )


def test_named_type_collection_and_optional_complex_members() -> None:
    types = """<TypeDefinition Name="Status" UnderlyingType="Edm.String"/>
        <ComplexType Name="Detail"><Property Name="Code" Type="M.Status"/></ComplexType>"""
    statuses = allowed('String="open"', 'String="closed"')
    open_only = allowed('String="open"')
    annotations = (
        f'<Annotations Target="M.Status">{statuses}</Annotations>'
        f'<Annotations Target="M.Detail/Code">{open_only}</Annotations>'
    )
    props = (
        '<Property Name="Info" Type="M.Detail"/>'
        '<Property Name="History" Type="Collection(M.Status)" Nullable="true"/>'
    )
    sql, report = recipe(metadata(props, types=types, annotations=annotations))
    assert len(report["allowed_values"]) == 3
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        for value in (None, "closed"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site SET Info__present=1,Info__Code=?", (value,))
        db.execute("UPDATE Site SET Info__present=1,Info__Code='open'")
        db.execute("INSERT INTO Site__History VALUES(1,0,'closed')")
        for value in (None, "other"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE Site__History SET value=?", (value,))


def test_projected_named_type_distinguishes_missing_from_explicit_null() -> None:
    types = (
        '<TypeDefinition Name="Status" UnderlyingType="Edm.String">'
        + allowed('String="open"')
        + "</TypeDefinition>"
    )
    xml = metadata("", types=types).replace(
        '<EntityType Name="Site">', '<EntityType Name="Site" OpenType="true">'
    )
    model = Model(xml)
    sql, report = compile_model(
        model, model.relationships(), open_properties=[("Map.Site", "Status", "Map.Status")]
    )
    assert report["allowed_values"][0]["column"] == "Status"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site(Id) VALUES(1)")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('UPDATE Site SET "@specified/Status"=1')
        db.execute("""UPDATE Site SET "@specified/Status"=1, Status='open'""")


def test_inline_parameter_domains_identify_function_and_action_overloads() -> None:
    domain = allowed('String="open"')
    param = f'<Parameter Name="status" Type="Edm.String">{domain}</Parameter>'
    binding = '<Parameter Name="sites" Type="Collection(M.Site)"/>'
    result = '<ReturnType Type="Edm.String"/>'
    operations = (
        f'<Function Name="Find">{param}{result}</Function>'
        f'<Function Name="Find" IsBound="true">{binding}{param}{result}</Function>'
        f'<Action Name="Set">{param}</Action>'
        f'<Action Name="Set" IsBound="true">{binding}{param}</Action>'
    )
    _, report = recipe(metadata("", types=operations))
    assert "allowed_values" not in report
    assert {rule["target"] for rule in report["application_allowed_values"]} == {
        "Map.Find(Edm.String)/status",
        "Map.Find(Collection(Map.Site),Edm.String)/status",
        "Map.Set()/status",
        "Map.Set(Collection(Map.Site))/status",
    }
    duplicate = f'<Annotations Target="M.Set(Collection(M.Site))/status">{domain}</Annotations>'
    with pytest.raises(ValueError, match="duplicate AllowedValues"):
        recipe(metadata("", types=operations, annotations=duplicate))


def test_operation_members_report_named_type_domains_for_scalars_and_items() -> None:
    types = '<TypeDefinition Name="Status" UnderlyingType="Edm.String"/>'
    operation = """<Action Name="Update">
      <Parameter Name="current" Type="M.Status"/>
      <Parameter Name="previous" Type="Collection(M.Status)"/>
      <Parameter Name="description" Type="Edm.String"/>
      <ReturnType Type="M.Status"/>
    </Action><Function Name="History"><ReturnType Type="Collection(M.Status)"/></Function>"""
    annotation = f'<Annotations Target="M.Status">{allowed('String="open"')}</Annotations>'
    _, report = recipe(metadata("", types=types + operation, annotations=annotation))
    assert "allowed_values" not in report
    assert {
        (rule["target"], rule["type_definition"], rule["reason"])
        for rule in report["application_allowed_values"]
    } == {
        (
            "Map.Update()/$ReturnType",
            "Map.Status",
            "validate the return value against the allowed values of Map.Status",
        ),
        (
            "Map.History()/$ReturnType",
            "Map.Status",
            "validate each collection item against the allowed values of Map.Status",
        ),
        (
            "Map.Update()/current",
            "Map.Status",
            "validate the parameter value against the allowed values of Map.Status",
        ),
        (
            "Map.Update()/previous",
            "Map.Status",
            "validate each collection item against the allowed values of Map.Status",
        ),
    }


@pytest.mark.parametrize("qualifier", ["", ' Qualifier="Short"'])
@pytest.mark.parametrize("first", ['String="ready"', 'Path="Label"'])
def test_duplicate_descriptions_on_one_value_report_the_owning_property(
    qualifier: str, first: str
) -> None:
    descriptions = (
        f'<Annotation Term="C.Description"{qualifier} {first}/>'
        f'<Annotation Term="Org.OData.Core.V1.Description"{qualifier} String="available"/>'
    )
    domain = allowed('String="open"').replace("</Record>", descriptions + "</Record>")
    xml = metadata(
        f'<Property Name="Status" Type="Edm.String">{domain}</Property>',
        refs='<Reference Uri="core.xml"><Include Namespace="Org.OData.Core.V1" Alias="C"/></Reference>',
    )
    with pytest.raises(
        ValueError, match="Map.Site/Status: invalid AllowedValues: duplicate Core.Description"
    ):
        recipe(xml)


def test_report_preserves_typed_literals_independently_of_sql_comparison_keys() -> None:
    domain = allowed('Decimal="1.200"', 'Decimal="1.2"', "<Null/>")
    types = f'<TypeDefinition Name="Price" UnderlyingType="Edm.Decimal" Scale="variable">{domain}</TypeDefinition>'
    _, report = recipe(metadata("", types=types))
    assert report["allowed_value_domains"]["Map.Price"] == {
        "primitive_type": "Edm.Decimal",
        "literals": [
            {"kind": "Decimal", "text": "1.200"},
            {"kind": "Decimal", "text": "1.2"},
            {"kind": "Null", "text": ""},
        ],
    }


def test_allowed_value_coverage_tracks_domains_without_storage() -> None:
    domain = allowed('String="open"')
    types = (
        f'<TypeDefinition Name="Status" UnderlyingType="Edm.String">{domain}</TypeDefinition>'
        '<ComplexType Name="Detail"><Property Name="Code" Type="Map.Status">'
        f"{domain}</Property></ComplexType>"
    )
    _, unused = recipe(metadata("", types=types))
    assert unused["unmapped_allowed_values"] == ["Map.Detail/Code", "Map.Status"]
    assert "allowed_values" not in unused

    sql, used = recipe(metadata('<Property Name="Detail" Type="Map.Detail"/>', types=types))
    assert "unmapped_allowed_values" not in used
    assert {item["target"] for item in used["allowed_values"]} == {"Map.Detail/Code", "Map.Status"}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_scoped_override_can_broaden_a_property_domain() -> None:
    member = '<Property Name="Code" Type="Edm.String">' + allowed('String="one"') + "</Property>"
    scoped = '<Annotations Target="M.Api/Sites/Code">' + allowed('String="two"') + "</Annotations>"
    container = '<EntityContainer Name="Api"><EntitySet Name="Sites" EntityType="M.Site"/></EntityContainer>'
    sql, report = recipe(metadata(member, annotations=container + scoped))
    assert "allowed_values" not in report
    assert "unmapped_allowed_values" not in report
    assert {r["target"] for r in report["application_allowed_values"]} == {
        "Map.Site/Code",
        "Map.Api/Sites/Code",
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,'two')")


def test_large_decimal_exponent_has_a_bounded_recipe() -> None:
    domain = allowed('Decimal="1e100000000"', 'Decimal="-1e-100000000"', 'Decimal="0.0012300"')
    sql, _ = recipe(
        metadata(f'<Property Name="Amount" Type="Edm.Decimal" Scale="floating">{domain}</Property>')
    )
    assert len(sql) < 10000
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,'000.00123000')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Amount='0.0123'")


def test_imported_annotation_with_document_local_alias() -> None:
    refs = '<Reference Uri="annotations.xml"><IncludeAnnotations TermNamespace="Org.OData.Validation.V1"/></Reference>'
    external = metadata(
        "",
        annotations='<Annotations Target="M.Site/Code">'
        + allowed('String="inside"')
        + "</Annotations>",
    )
    external = external.replace('Alias="V"', 'Alias="Valid"').replace('Term="V.', 'Term="Valid.')
    external = external.replace("<Record>", '<Record Type="Valid.AllowedValue">')
    source = metadata('<Property Name="Code" Type="Edm.String"/>', refs=refs)
    sql, report = recipe(source, references={"annotations.xml": external})
    assert report["allowed_values"][0]["target"] == "Map.Site/Code"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,'inside')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Site SET Code='outside'")


def test_dynamic_and_qualified_rules_do_not_enforce_partial_lists() -> None:
    rules = allowed('String="one"', 'Path="Other"') + allowed(
        'String="two"', qualifier=' Qualifier="Tablet"'
    )
    sql, report = recipe(metadata(f'<Property Name="Code" Type="Edm.String">{rules}</Property>'))
    assert "allowed_values" not in report
    assert [r["qualifier"] for r in report["application_allowed_values"]] == [None, "Tablet"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Site VALUES(1,'three')")


@pytest.mark.parametrize("guarded", [False, True])
def test_default_verification_uses_the_active_domain(guarded: bool) -> None:
    prop = (
        '<Property Name="Code" Type="Edm.String" DefaultValue="no">'
        + allowed('String="yes"')
        + "</Property>"
    )
    types = '<ComplexType Name="Detail">' + prop + "</ComplexType>" if guarded else ""
    with pytest.raises(ValueError, match="DefaultValue violates"):
        recipe(
            metadata('<Property Name="Info" Type="M.Detail"/>' if guarded else prop, types=types)
        )


def test_duplicate_declaration_and_bad_literal_fail_at_compile_time() -> None:
    prop = '<Property Name="Code" Type="Edm.Byte">' + allowed('Int="3"') + "</Property>"
    with pytest.raises(ValueError, match="Map.Site/Code: duplicate AllowedValues"):
        recipe(
            metadata(
                prop,
                annotations='<Annotations Target="M.Site/Code">' + allowed() + "</Annotations>",
            )
        )
    with pytest.raises(ValueError, match="Map.Site/Code: invalid AllowedValues"):
        recipe(metadata(prop.replace('Int="3"', 'Int="256"')))
