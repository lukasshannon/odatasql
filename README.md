# odatasql

Turn an OData model into typed relational tables, keys and relationships. Generate SQL offline from an EDMX file or capture. With an authorized service, you can also extract records and verify the resulting database.

**New in v2.0.0** — Detect the likely source engine, trace column decisions to OData declarations and generate native SQL snapshots. See the [migration guide](docs/migration.md) before changing existing pipelines.

## Supported scope

ODataSQL compiles OData XML metadata into an offline SQLite recipe on Python 3.12+ and SQLite 3.38+. Entity types map to typed tables, structural properties to columns or owned tables, and supported navigations to foreign keys or link tables. The compiler also produces a property-by-property HTML report, a schema diagram, and a machine-readable mapping. The population command can load paged JSON entity sets when the model has closed, keyed, scalar entities and foreign keys supplied by declared properties or expanded navigations. [Storage model](docs/storage.md)

The optional crawler captures a service definition for offline use. Selecting the Dataverse adapter adds Choice values and localized labels to the SQLite recipe and HTML report. Release tests cover the adapter with simulated Dataverse responses. [Capture guide](docs/capture.md#dataverse-choices)

Review `coverage` in `mapping.json` or **Per-feature coverage** in `schema.html` for the rules enforced by SQLite, checked by codecs, or left to callers. Use `odatasql compile --strict` to reject covered enforcement gaps. [Strict compilation](docs/storage.md#strict-compilation)

Known limits include alternate keys across navigations, some complex or recursive navigation bindings, subtype-specific containment, some recursive complex types, service-defined collations, dynamic allowed values, and geographic operations. [Known limitations](TODO.md)

## Install

Use Python 3.12 or later with SQLite 3.38 or later. Check the SQLite version with `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.

Install the tested v2.0.0 wheel directly from GitHub without signing in. The SHA-256 pin checks the download against the wheel from [CI](https://github.com/lukasshannon/odatasql/actions/runs/49438347953).

```sh
python -m pip install "https://github.com/lukasshannon/odatasql/releases/download/v2.0.0/odatasql-2.0.0-py3-none-any.whl#sha256=acbe17067a6c7077580722f28f213c37a9d25d06b6c38e632a4cac6cde48217d"
```

Run `odatasql --help` to check the installation. The wheel includes all offline generators. Live database loading requires the relevant optional driver. For example, install PostgreSQL support with `python -m pip install "odatasql[postgresql] @ https://github.com/lukasshannon/odatasql/releases/download/v2.0.0/odatasql-2.0.0-py3-none-any.whl#sha256=acbe17067a6c7077580722f28f213c37a9d25d06b6c38e632a4cac6cde48217d"`. The examples below use the repository's `examples/` directory and show driver installation from a checkout.

### Install from source

```sh
git clone https://github.com/lukasshannon/odatasql.git
cd odatasql
python -m venv .venv
```

Activate the environment with `.venv/Scripts/Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS and Linux. Then run `python -m pip install .`. The separate SQLite CLI is useful for running the sample queries.

## Choose a workflow

| Goal | Command | Output |
|---|---|---|
| Preserve the original SQLite layout | `compile`, `populate` or `fetch` | SQLite recipe or populated database |
| Inspect source evidence without reading records | `detect` | Ranked engines and frameworks, confidence and reasons |
| Keep storage evidence in SQLite | `reconstruct --dialect sqlite` | Enriched schema and reports, plus `data.sqlite` with `--with-data` |
| Generate a native database | `reconstruct --dialect TARGET` | SQL scripts, mapping and provenance for the selected target |
| Check a trusted native snapshot | `load` then `verify` | Catalog checks, row and cell comparisons and optional behavior differences |

For a first offline run, generate a PostgreSQL snapshot from the bundled rows. No database or driver is needed for this step.

```sh
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect postgresql --out build/messages
```

Open `build/messages/schema.html`. The native mapping lists each column's proposed and final type, source declarations, evidence, alternatives and limitations. `source_store` distinguishes observed, conflicting and unknown store types. Review `unresolved_relationships` and the verification report before relying on inferred joins. Keep the whole folder private. Scripts and `values.jsonl` contain recoverable data. Checksums detect changes but cannot establish who produced a recipe.

[Reconstruction commands, artifacts and limitations](docs/migration.md) · [Source and storage fields](docs/source.md) · [Integration tests](docs/development.md#cross-engine-checks)

## Identify the source database

```sh
odatasql detect examples/catalog-v4/metadata.edmx
odatasql detect capture --format json
odatasql detect capture --engine sqlserver --dialect postgresql
```

Detection works offline. It ranks possible databases and frameworks separately, explains conflicting evidence and marks SQLite as a fallback when the source is unclear. Use `--engine` to override the source and `--dialect` to plan a target. Compilation and population still produce SQLite. Look for `provenance` in `mapping.json` and the population report, or **Engine provenance** in the schema documentation. [Scoring, CLI options and privacy](docs/detection.md)

## SAP HANA snapshots

Generate scripts offline with the base package. For live loading and verification, review the [SAP driver terms](https://pypi.org/project/hdbcli/) and install the optional driver from a source checkout.

```sh
python -m pip install ".[hana]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect hana --schema messages --out build/hana
odatasql load build/hana --prompt-connection
odatasql verify build/hana --prompt-connection
```

Use a new schema name. At the hidden prompt supply a tenant SQL endpoint such as `hana+tls://user:password@db.example:443`. The loader verifies an existing schema without modifying it. See the [SAP HANA guide](docs/hana.md) for privileges, storage choices and testing.

## Oracle snapshots

Offline generation works without the optional driver.

```sh
python -m pip install ".[oracle]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect oracle --schema messages --out build/oracle
odatasql load build/oracle --prompt-connection
odatasql verify build/oracle --prompt-connection
```

Use a dedicated empty Oracle schema owned by MESSAGES. At the hidden prompt, supply a URI like `oracle+tcps://messages:password@db.example:2484/service`. Oracle commits DDL separately. Read the [Oracle guide](docs/oracle.md) for privileges, empty values, recovery and disposable tests.

## MySQL and MariaDB snapshots

The base package can generate SQL offline. The optional MySQL driver supports both MySQL 8.4 and MariaDB 11.4.

```sh
python -m pip install ".[mysql]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect mysql --schema messages --out build/mysql
odatasql load build/mysql --prompt-connection
odatasql verify build/mysql --prompt-connection
```

For MariaDB, use `--dialect mariadb` and a new output directory. At the hidden prompt, enter a server URI with the matching scheme, such as `mariadb://user@localhost:3306`. The schema name selects a dedicated database. A failed import can leave empty tables because schema changes commit separately. [Types, credentials, disposable tests and recovery](docs/mysql.md)

## PostgreSQL snapshots

Generate PostgreSQL scripts offline with the base package. Install the optional driver to load and verify them.

```sh
python -m pip install ".[postgresql]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect postgresql --out build/pg
odatasql load build/pg --prompt-connection
odatasql verify build/pg --prompt-connection
```

Use a PostgreSQL connection string at the hidden prompt. For a disposable local test with Docker, run `odatasql load build/pg --test-container`. For a live OData service, use `odatasql reconstruct capture --dialect postgresql --with-data --prompt-token --out build/live`. Keep generated data private and load only trusted recipes. [PostgreSQL types, precision and verification](docs/postgresql.md)

## SQL Server and Azure SQL snapshots

Generate native T-SQL without a running server. This offline example includes four fictional messages.

```sh
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect sqlserver --out build/native
```

For a captured service, run `odatasql reconstruct capture --dialect azure-sql --with-data --prompt-token --out build/cloud`. The output includes executable SQL, a mapping, source evidence, data and comparison files. Keep it private. To load a trusted recipe into a new schema inside an existing database, install `python -m pip install ".[sqlserver]"` and a SQL Server ODBC driver.

```sh
odatasql load build/native --prompt-connection
odatasql verify build/native --prompt-connection
```

Loading verifies the table structure and extracted values before committing. [Native types, supported models, lossless fallbacks, disposable Docker tests and limitations](docs/sqlserver.md)

## SQLite snapshots with source provenance

```sh
odatasql reconstruct examples/catalog-v4/metadata.edmx --dialect sqlite --out build/catalog
odatasql reconstruct capture --dialect sqlite --with-data --prompt-token --out build/snapshot
```

The first command generates a portable schema and reports. The second also produces `data.sqlite` from a completed capture and the live service. Inspect `provenance.md`, or query `__odatasql_columns` for the source type, SQLite declaration, affinity and comparison rule. The actual metadata table names are in `mapping.json` under `provenance.sqlite_profile.metadata_tables`. Reconstruction also uses this profile when detection selects SQLite.

Safe character and integer declarations can retain their source names. Exact decimals and precise timestamps use text. The legacy `compile`, `populate` and `fetch` workflows retain their existing SQLite layouts. See [SQLite fidelity and browser usage](docs/sqlite-profile.md) for constraints, original key values, comparison limits and examples.

## Optional behavioral probes

```sh
odatasql reconstruct capture --dialect sqlserver --probe --probe-budget 12 --prompt-token --out build/observed
```

Use this only on a service you are authorized to query. Add `--with-data` to load rows into the recipe before probing. Probes use serial GETs with a one-second minimum delay. Each attempt, including retries, consumes both the probe budget (default 12) and the remaining `--max-requests` allowance. Add `--probe-errors` only with explicit permission for an intentionally invalid field selection, which may appear in server logs. Without `--probe`, reconstruction makes no behavioral requests. The separate `populate --probe` still checks set readability.

See `provenance.md` and `mapping.json` under `provenance.behavior` for control outcomes, case, accent, whitespace and ordering comparisons, numeric and timestamp precision, anonymous format summaries and skipped checks. Native `load` and `verify` replay comparisons and report differences in `verification.json` and `verification.md`. SQLite checks its built-in defaults during reconstruction. These observations describe the service and target defaults. They cannot prove the source engine or individual column collations. [Probe fields, safety and interpretation](docs/behavior.md)

## Quick start

Replace the URL with your OData service root. You can also pass its `$metadata` URL.

```sh
odatasql capture --service-url https://example.org/odata/ --mode check --out build/capture
odatasql inspect build/capture
odatasql compile build/capture --out build/recipe
sqlite3 build/service.db ".read build/recipe/schema.sql" ".tables"
```

Use `--prompt-token` to enter a bearer token without putting it in shell history. For automation, `--token-stdin` reads the token from a secure input stream. Use HTTPS for authenticated services. Keep captures and databases outside version control. [Capture and authentication](docs/capture.md)

Use `capture --mode full` to follow external metadata references and check additional routes advertised by the service or declared by an adapter. Read `metadata-report.json` in the capture directory for HTTP results, failures and saved files. The compiler uses verified XML references from that capture offline. Supply any missing XML with `--reference URI FILE`. [Full capture](docs/capture.md#full-capture-and-metadata-report)

Open `build/recipe/schema.html` to review each property and its storage. If navigation mappings are inferred or depend on loader behavior, review `mapping.json` before importing rows. [External schema documents](docs/external-schemas.md)

For a supported flat model, use the completed capture to create a populated database.

```sh
odatasql populate build/capture --out build/populated.db
sqlite3 build/populated.db "PRAGMA foreign_key_check;" "PRAGMA integrity_check;"
```

Pass `--prompt-token` or `--token-stdin` again if the service requires authentication. Population uses conventional entity-set routes and follows same-route pagination. For an inferred foreign key, the loader expands a single-valued navigation from the dependent set when available. It otherwise expands the inverse navigation on the principal set and indexes the related identities, including composite keys. The default publishes a new file after all selected entity sets load and SQLite integrity checks pass. Use `odatasql fetch` for one credential prompt, or opt into partial loads and safe replacement. [Population guide](docs/populate.md) Models with collections, singletons, inheritance, open types, link tables, partially inferred relationships or unsupported primitive representations still require a separate loader.

Try a fully offline example using fictional inventory data.

```sh
odatasql compile examples/catalog-v4/metadata.edmx --out build/catalog
sqlite3 build/catalog.db ".read build/catalog/schema.sql" ".read examples/catalog-v4/rows.sql" "PRAGMA foreign_key_check;" "PRAGMA integrity_check;"
```

## Command line

Run `python -m odatasql` or `python -m odatasql --help` to see the commands. Both `odatasql` and `odata-sql` are available after installation.

```sh
odatasql capture --help
odatasql inspect examples/catalog-v4/metadata.edmx
odatasql compile examples/catalog-v4/metadata.edmx --out build/catalog
```

For Dataverse Choice values and localized labels, select the Dataverse adapter during capture. Compile the saved directory to include lookup tables in SQLite and labels beside each property in the HTML report. [Dataverse capture and SQL example](docs/capture.md#dataverse-choices)

The [example datasets](examples/README.md) include offline models, SQLite rows, a saved Northwind capture, and live service commands.

## Compile a schema

From the repository root, use Python 3.12 or later and SQLite 3.38 or later. The compiler uses the Python standard library.

```sh
python -m odatasql.sqlite examples/catalog-v4/metadata.edmx --out build/catalog
sqlite3 catalog.sqlite ".read build/catalog/schema.sql"
```

Use a new database for the recipe. Enable `PRAGMA foreign_keys = ON` on each writing connection. When `mapping.json` lists `recursive_triggers` under `required_pragmas`, also enable `PRAGMA recursive_triggers = ON` on that connection. The **SQLite connection settings** section of `schema.html` has the statements to run before starting a transaction. Every compilation writes four files in the output directory.

| File | Contents |
|---|---|
| [schema.sql](examples/catalog-v4/recipe/schema.sql) | Executable SQLite schema |
| [mapping.json](examples/catalog-v4/recipe/mapping.json) | OData names, storage mappings, relationships, and input hashes |
| [schema.md](examples/catalog-v4/recipe/schema.md) | Mermaid diagram of every generated table, view, column, primary key, and foreign key. Open it on GitHub or in a Markdown preview with Mermaid support. |
| [schema.html](examples/catalog-v4/recipe/schema.html) | Standalone offline view. Each OData property links to its physical SQLite columns or tables, with nested members, inherited keys, navigation joins, and a diagram of the generated schema. |

Open **Source** in the HTML or Markdown recipe to review versions, namespaces, containers and annotations. In `mapping.json`, use `source.targets` to find the original declarations and each property's `storage` to read its SQLite encoding. Keep the original XML files for byte-level details and review annotations before sharing a recipe. [Source metadata and storage guide](docs/source.md)

The compiler and metadata inspector resolve XML elements by namespace. For example, an extension can attach a custom element named `Property` to a complex type. Only the EDM declaration contributes a column to SQLite and a property row to the HTML view. [CSDL annotation elements](https://learn.microsoft.com/en-us/openspecs/windows_protocols/mc-csdl/d51fd43f-1a10-4314-98da-7c1650086bc9)

## Documentation

- [Catalog example](docs/catalog.md)
- [Compile with external schema documents](docs/external-schemas.md)
- [Capture metadata](docs/capture.md)
- [SQLite storage and relationships](docs/storage.md)
- [Primitive type mappings](docs/types.md)
- [Inspect local response samples](docs/inspection.md)
- [Development checks](docs/development.md)

## Tests

The test suites under `tests/` cover capture, metadata models, SQLite storage, relationships, primitive types, generated output, and inspection tools. Run the whole suite with `python -m pytest` or select a directory, for example `python -m pytest tests/relationships`.

## Licensing

Original project materials use the MIT license. Upstream standards and separately installed dependencies have their own terms. [Project license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
