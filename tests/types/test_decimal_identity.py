"""Exercise decimal key identity through generated SQLite constraints and defaults."""

import sqlite3
from contextlib import closing
from decimal import Decimal, InvalidOperation, localcontext

import pytest

from odatasql import edm
from odatasql.sqlite import MappingReport
from odatasql.sqlite.compiler import compile_model
from odatasql.sqlite.model import Model


@pytest.mark.parametrize("trap", [False, True])
def test_decimal_codec_rejects_malformed_text_in_any_application_context(trap: bool) -> None:
    with localcontext() as context:
        context.traps[InvalidOperation] = trap
        context.prec = 2
        context.clear_flags()
        for convert in (edm.Decimal.to_sql, edm.Decimal.to_sql_key, edm.Decimal.from_sql):
            with pytest.raises(ValueError, match="Invalid decimal text"):
                convert("broken")
        assert edm.Decimal.to_sql("NaN") == "NaN"
        assert edm.Decimal.to_sql("123456789.0100") == "123456789.0100"
        assert not context.flags[InvalidOperation]


@pytest.mark.parametrize("value", [True, False, (0, (3,), 0)])
def test_decimal_codec_rejects_non_numeric_python_inputs(value: object) -> None:
    with pytest.raises(TypeError, match="Expected a Decimal, integer, or decimal text"):
        edm.Decimal.to_sql(value)  # type: ignore[arg-type]


def account_schema() -> tuple[str, MappingReport]:
    model = Model("""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Books" Alias="B">
        <TypeDefinition Name="AccountCode" UnderlyingType="Edm.Decimal" Scale="variable"/>
        <EntityType Name="Account"><Key><PropertyRef Name="Code"/></Key>
          <Property Name="Code" Type="B.AccountCode" Nullable="false"/>
          <Property Name="Tags" Type="Collection(Edm.String)" Nullable="false"/>
          <NavigationProperty Name="Entries" Type="Collection(B.Entry)" Partner="Account">
            <OnDelete Action="SetDefault"/>
          </NavigationProperty>
        </EntityType>
        <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="AccountCode" Type="B.AccountCode" DefaultValue="0001.00"/>
          <Property Name="Amount" Type="Edm.Decimal" Scale="variable"/>
          <NavigationProperty Name="Account" Type="B.Account" Partner="Entries">
            <ReferentialConstraint Property="AccountCode" ReferencedProperty="Code"/>
          </NavigationProperty>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    return compile_model(model, model.relationships())


def test_decimal_keys_have_one_storage_spelling_and_keep_fractional_precision() -> None:
    sql, _ = account_schema()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        for value in ("0", "-1", "100", "-0.0000000000000000001", "9007199254740993.0000000000001"):
            db.execute("INSERT INTO Account VALUES (?)", (value,))
        for alternate in (
            "-0",
            "00",
            "-00",
            "0.0",
            "-01",
            "-1.00",
            "0100",
            "100.00",
            "9007199254740993.00000000000010",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO Account VALUES (?)", (alternate,))
        db.execute("INSERT INTO Account VALUES ('9007199254740993.0000000000002')")
        assert db.execute("SELECT count(*) FROM Account").fetchone() == (6,)


def test_declared_references_defaults_and_collection_owners_use_the_same_decimal_key() -> None:
    sql, report = account_schema()
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Account VALUES ('1'),('2.5')")
        db.execute("INSERT INTO Account__Tags VALUES ('2.5',0,'active')")
        db.execute("INSERT INTO Entry VALUES (5,'2.5','0002.500')")
        db.execute("INSERT INTO Entry(Id) VALUES (6)")
        db.execute("DELETE FROM Account WHERE Code='2.5'")
        assert db.execute("SELECT * FROM Entry ORDER BY Id").fetchall() == [
            (5, "1", "0002.500"),
            (6, "1", None),
        ]
        assert db.execute("SELECT count(*) FROM Account__Tags").fetchone() == (0,)
        for entity, prop in [("Books.Account", "Code"), ("Books.Entry", "AccountCode")]:
            field = report["entities"][entity]["properties"][prop]
            assert field["key_codec"] == "odatasql.edm.Decimal.to_sql_key"
            assert "to_sql_key" in " ".join(field["notes"])
        assert "key_codec" not in report["entities"]["Books.Entry"]["properties"]["Amount"]


@pytest.mark.parametrize(
    ("value", "key"),
    [
        ("-0.000", "0"),
        ("00001200.0", "1200"),
        ("-0.001000", "-0.001"),
        (Decimal("987654321098765432109876543210.0000100"), "987654321098765432109876543210.00001"),
        ("1E+6", "1000000"),
        ("INF", "INF"),
        ("-INF", "-INF"),
        ("NaN", "NaN"),
    ],
)
def test_decimal_key_codec_is_independent_of_decimal_context(
    value: Decimal | str, key: str
) -> None:
    with localcontext() as context:
        context.prec = 3
        assert edm.Decimal.to_sql_key(value) == key
        assert edm.Decimal.to_sql_key(key) == key


def test_extreme_precision_and_scale_keep_small_remaining_digit_limits() -> None:
    precision = "1" + "0" * 5000
    scale = "9" * 5000
    model = Model(f"""<Edmx xmlns="http://docs.oasis-open.org/odata/ns/edmx" Version="4.01">
      <DataServices><Schema xmlns="http://docs.oasis-open.org/odata/ns/edm" Namespace="Books">
        <EntityType Name="Entry"><Key><PropertyRef Name="Id"/></Key>
          <Property Name="Id" Type="Edm.Int32" Nullable="false"/>
          <Property Name="Fraction" Type="Edm.Decimal" Precision="{precision}" Scale="{scale}"/>
          <Property Name="Amount" Type="Edm.Decimal" Precision="{precision}" Scale="2"/>
          <Property Name="Estimate" Type="Edm.Decimal" Precision="{precision}" Scale="floating"/>
        </EntityType>
      </Schema></DataServices></Edmx>""")
    sql, _ = compile_model(model, model.relationships())
    assert precision not in sql and scale not in sql
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        db.execute("INSERT INTO Entry VALUES (1, '9.123456', '12345.67', 'INF')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Entry SET Fraction='10'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE Entry SET Amount='0.001'")
    with pytest.raises(ValueError, match="Scale exceeds Precision"):
        edm.Decimal.precision_scale({"Precision": scale, "Scale": precision})
