# SQL Server and Azure SQL Database snapshots

Use Python 3.12+ and SQLite 3.38+ to compile a model. The compiler uses the existing relational layout for naming, structural paths and key pairs. The native profile generates T-SQL directly from that layout and the EDM properties. No server, ODBC driver or Docker installation is needed to generate scripts.

## Generate a schema

Run from a source checkout.

```sh
python -m pip install .
odatasql reconstruct examples/catalog-v4/metadata.edmx --dialect sqlserver --out build/catalog
odatasql reconstruct examples/catalog-v4/metadata.edmx --dialect azure-sql --out build/azure
```

Use a new directory per snapshot. Open `schema.html` for the table list, types, generation rules, foreign keys and limitations. Review `mapping.json` and `provenance.json` before importing data.

By default `reconstruct` follows the [selected source engine](detection.md). Use `--engine` to override detection and `--dialect` to independently select `sqlserver`, `azure-sql`, [`postgresql`](postgresql.md), [`oracle`](oracle.md), [`mysql` or `mariadb`](mysql.md), or `sqlite`. Other detected engines require an explicit supported dialect. SQLite is the fallback for inconclusive evidence. The target is chosen before downloading records. The final assessment can reflect additional traffic without changing the chosen target. Existing `compile`, `populate` and `fetch` remain SQLite commands.

## Optional comparison checks

See [behavioral probes](behavior.md) to record evidence from the service and replay comparisons on the destination. Differences are advisory and independent of snapshot integrity.

## Read data

Use a completed capture or give a service root directly. A direct URL runs a metadata check first. For referenced schemas, use an existing full capture or repeat `--reference URI FILE` with local schema files.

```sh
odatasql reconstruct capture --dialect sqlserver --with-data --prompt-token --schema snapshot_01 --out build/native
odatasql reconstruct --service-url https://example.org/odata/ --dialect azure-sql --with-data --prompt-token --delay 1 --max-requests 1000 --page-size 100 --out build/cloud
```

Existing authentication, header and proxy options apply. Keep credentials out of shell arguments. `--prompt-token`, `--token-stdin`, `--prompt-header` and `--header-stdin` are available. Use HTTPS for credentials. The default delay is one second and the budget is 10,000 requests including retries and the initial check. The reader follows server continuations, uses the existing paging and inferred-navigation machinery and performs no source writes. Without `--with-data` no record load runs.

For offline data, supply a directory with one UTF-8 `<EntitySet>.jsonl` per set, including empty files for empty sets. Each line contains one OData record with all its structural properties. This input is separate from a metadata capture. A small complete example using the bundled external schema follows.

```sh
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect sqlserver --out build/offline
```

## Load and verify

Install the optional extra and a compatible [Microsoft SQL Server ODBC driver](https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server). The database must already exist. Choose a dedicated empty schema name with `--schema` during generation (default `odata`). It must start with an ASCII letter or underscore, contain only ASCII letters, digits and underscores, and have at most 128 characters. ODataSQL creates that schema inside the database selected by your connection.

```sh
python -m pip install ".[sqlserver]"
odatasql load build/native --prompt-connection
odatasql verify build/native --prompt-connection
```

Enter a complete ODBC connection string at the hidden prompt. A Windows integrated-authentication example is `Driver={ODBC Driver 18 for SQL Server};Server=localhost;Database=Snapshots;Trusted_Connection=yes;Encrypt=yes;`. Use the correct host, authentication and certificate trust for your deployment. For Azure SQL, connect directly to the target database using an Azure-compatible driver and authentication method. For automation use `--connection-stdin` with a secure one-line secret stream. ODataSQL does not put the connection string into the recipe.

**Only load trusted, reviewed recipes.** Scripts are executable SQL. File hashes detect accidental changes and do not authenticate the author. Use a dedicated database account with only the required schema creation, table creation, alteration, insert, select and catalog access. Verification needs read and catalog access.

- `load` executes the fragments in one transaction on one connection. It checks the new schema and each value before commit. A loading error or failed comparison rolls back the new schema. An existing schema is verified without writing. A mismatch returns a failing exit code.
- `verify` reads the target and the saved comparison data. It does not query the OData service again. The verification reports contain names, counts and failure categories. Review `verification.json` and `verification.md` after a completed comparison.
- For manual installation, execute `reconstruct.sql` as a UTF-8 batch in a fresh session against the chosen database. It guards against reusing an existing schema. It creates tables, inserts rows with explicit identity values and adds checked foreign keys after data, allowing cycles. Run `verify` separately. Manual execution commits before comparison.

### Disposable integration test

For non-production testing with a local x86-64 Linux Docker engine, install the same Python extra and ODBC driver. Review the [SQL Server Developer container prerequisites and licensing](https://learn.microsoft.com/en-us/sql/linux/install-upgrade/quickstart-install-docker). Only use the following command if you accept those terms.

```sh
odatasql load build/catalog --test-container --accept-eula
```

This uses `mcr.microsoft.com/mssql/server:2022-latest`, a random loopback port, a temporary password and a fresh database. It removes the container after the test. Docker administrators can inspect the temporary environment while it runs. Budget disk space for the image, data and transaction log. The image can remain cached. Both dialects share the tested SQL Server subset. A local SQL Server test cannot verify Azure service permissions, networking or service-specific behavior.

To run integration tests against your own **disposable** database, provide an ODBC string through the `ODATASQL_TEST_CONNECTION` environment variable and run `python -m pytest tests/output/test_sqlserver.py`. Tests create uniquely named schemas and intentionally change sample rows and tables. Without this variable the database tests are skipped.

## Artifacts and fidelity

- `schema.sql`, `data.sql`, `constraints.sql` and the combined `reconstruct.sql` are deterministic for the same inputs and options. Tables precede inserts and trusted foreign keys come last.
- **Protect the whole directory.** The insert scripts and `values.jsonl` contain record data. Hexadecimal SQL literals are reversible. The comparison stream contains typed values by physical row, including lexical distinctions where retained. Source metadata can contain implementation details. Temporary sorting and verification need local disk space.
- `mapping.json` includes the source index, entity paths, table and column decisions, ordered keys, row counts and artifact digests. `provenance.json` and `provenance.md` cover detection, alternatives, differences and unresolved relationships. Source types remain unknown unless explicitly annotated. A proposed SQL representation is a target decision.
- Exact decimals use `decimal(p,s)` within the 38-digit limit. Missing bounds, excessive scale, signed decimal zero and precision overflow can switch a whole column to text. Int64 uses `bigint`. Booleans use `bit`. GUIDs use `uniqueidentifier`. Binary uses raw bytes. Unicode text uses UTF-16 units and widens to avoid truncation or unwanted padding. Text comparisons use the database collation.
- Dates, times, local timestamps and offset timestamps use `date`, `time`, `datetime2` and `datetimeoffset` when representable. Excess fractional precision, out-of-range dates, legacy wire timestamps and durations use text where needed. Explicit generated keys are retained. Computed concurrency bytes use writable binary storage, so the engine does not regenerate them.
- Verification checks table and column inventory, types, nullability, identity, primary keys, foreign key column order and trust, counts and individual cells using a temporary disk index. It reports equivalent spellings separately. It compares timestamp offsets as well as local clock values. It checks the extracted snapshot, without asserting isolation across live pages or preserving every byte of JSON syntax.

## Limits

Record loading requires unambiguous closed, keyed entity sets. Simple nested properties, one level of structural collections and self-recursive collections such as the recursive outline example are supported. Singletons, joined inheritance, open types, relationship link tables, other nested collections and some spatial or generated layouts require separate handling. For these, try schema-only generation first. The bundled v4 catalog demonstrates schema generation. Local rows must supply any required generated reference columns. A required field that cannot be resolved, an unsafe identifier or an incompatible key fails the operation. SQLite application checks, triggers, views, defaults, indexes and additional adapter-specific lookup data do not automatically become native behavior. The snapshot uses NO ACTION for foreign keys. Comparison behavior, source expressions, permissions and other unexposed properties remain unverified.
