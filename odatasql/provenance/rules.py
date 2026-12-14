"""Stable, versioned indicators shared by metadata and HTTP observation."""

from dataclasses import dataclass

ENGINES = ("sqlserver", "azure-sql", "postgresql", "mysql", "mariadb", "oracle", "hana", "sqlite")
PRODUCTS = {
    "sqlserver": ("sql server", "microsoft sql server", "sqlserver", "mssql"),
    "azure-sql": ("azure sql", "azure sql database", "microsoft azure sql database", "azure-sql"),
    "postgresql": ("postgresql", "postgres"),
    "mysql": ("mysql",),
    "mariadb": ("mariadb",),
    "oracle": ("oracle", "oracle database"),
    "hana": ("hana", "sap hana", "saphana"),
    "sqlite": ("sqlite", "sqlite3"),
}
STORE_TYPES = {
    "sqlserver": ("datetime2", "datetimeoffset", "uniqueidentifier", "rowversion", "nvarchar(max)"),
    "postgresql": ("jsonb", "bytea", "timestamptz", "int4range"),
    "mysql": ("mediumint", "longtext", "tinyint unsigned"),
    "mariadb": ("mediumint", "longtext", "tinyint unsigned"),
    "oracle": ("varchar2", "nvarchar2", "binary_double"),
    "hana": ("seconddate", "shorttext", "alphanum"),
}
DRIVERS = {
    "sqlserver": (
        "system.data.sqlclient",
        "microsoft.data.sqlclient",
        "com.microsoft.sqlserver.jdbc",
    ),
    "postgresql": ("npgsql", "org.postgresql.util.psqlexception", "psycopg"),
    "mysql": ("mysql.data.mysqlclient", "com.mysql.cj"),
    "mariadb": ("org.mariadb.jdbc", "mariadbconnector"),
    "oracle": ("oracle.manageddataaccess", "oracle.jdbc", "oracle.dataaccess"),
    "hana": ("sap.data.hana", "com.sap.db.jdbc"),
    "sqlite": ("microsoft.data.sqlite", "system.data.sqlite", "sqlite3.operationalerror"),
}


@dataclass(frozen=True)
class Rule:
    """One independent scoring family, counted at most once per candidate."""

    candidate: str
    family: str
    weight: int
    reason: str
    framework: bool = False


RULES: dict[str, Rule] = {}
for engine in ENGINES:
    RULES[f"product.{engine}"] = Rule(
        engine, "product", 100, "Explicit database product declaration"
    )
    RULES[f"header.{engine}"] = Rule(
        engine, "header", 30, "Database product header, possibly set by a gateway"
    )
    RULES[f"error.{engine}"] = Rule(
        engine, "error", 30, "Database product signature in an OData error"
    )
    if engine in STORE_TYPES:
        RULES[f"store.{engine}"] = Rule(
            engine, "store", 50, "Characteristic store type in a storage annotation"
        )
    if engine in DRIVERS:
        RULES[f"driver.{engine}"] = Rule(
            engine, "driver", 50, "Recognized database provider or exception type"
        )

RULES.update(
    {
        "ef.clr": Rule(
            "entity-framework", "clr", 50, "Entity Framework custom CLR annotation", True
        ),
        "ef.generated": Rule(
            "entity-framework", "generation", 10, "Legacy store generation convention", True
        ),
        "ef.context": Rule("entity-framework", "name", 3, "Container name ends in DbContext", True),
        "ef.assembly": Rule(
            "entity-framework", "assembly", 50, "Entity Framework assembly identifier", True
        ),
        "ef6.assembly": Rule("ef6", "assembly", 50, "EntityFramework major version 6", True),
        "efcore.assembly": Rule(
            "ef-core", "assembly", 50, "Entity Framework Core identifier", True
        ),
        "sap.annotation": Rule(
            "sap-gateway", "vocabulary", 30, "SAP OData vocabulary, also usable elsewhere", True
        ),
        "sap.gateway": Rule("sap-gateway", "product", 50, "SAP Gateway identifier", True),
        "olingo.library": Rule("apache-olingo", "library", 50, "Apache Olingo identifier", True),
        "aspnet.odata": Rule("aspnet-odata", "library", 50, "ASP.NET OData library", True),
        "aspnet.header": Rule("aspnet", "host", 10, "ASP.NET hosting header", True),
        "sql.concurrency": Rule(
            "sqlserver", "shape", 10, "Computed fixed-concurrency binary resembles rowversion"
        ),
    }
)
