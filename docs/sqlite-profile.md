# SQLite reconstruction

Use `reconstruct --dialect sqlite` for a snapshot with source evidence. The same profile applies when detection or fallback selects SQLite. Use `compile`, `populate` or `fetch` to keep the legacy schema and table inventory.

```sh
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --dialect sqlite --out build/messages
odatasql reconstruct --service-url https://example.org/odata/ --dialect sqlite --with-data --prompt-token --probe --out build/data
```

The first command works offline. It writes `schema.sql`, `mapping.json`, the HTML and Markdown schema reports, and JSON and Markdown provenance. Run the SQL against an empty database. The second command uses the live service and produces `data.sqlite` and `data.sqlite.report.json`. The existing population limits apply, including closed, flat, keyed entity sets. Referenced schemas must be available for compilation. Local JSONL rows are available with the SAP HANA, Oracle, MySQL, MariaDB, PostgreSQL and SQL Server profiles.

During population a temporary validated database supplies the final rows. Plan for disk space for both copies. Before publishing, the loader compares rows and SQLite storage classes in primary key order, checks counts, runs `foreign_key_check` and `integrity_check`, and records `snapshot_checks` in the report. This comparison covers the transfer from the staged database. It cannot establish isolation between live API pages.

## Inspect a database

The reserved prefix is `__odatasql_`. If an existing schema object occupies that prefix, the compiler prepends underscores until the prefix is free. Check `provenance.sqlite_profile.metadata_tables` in the mapping before constructing queries. With the default names, try the following.

```sql
SELECT name, value FROM __odatasql_provenance ORDER BY name;
SELECT table_name, column_name, primitive, source_status, source_type,
       declared_type, affinity, representation, collation_name
FROM __odatasql_columns ORDER BY table_name, column_name;
SELECT id, outcome, attempts, observed, target, comparison FROM __odatasql_probes;
```

The first table holds the engine assessment, evidence, input digests and limitations. The second describes scalar declarations. The third records any optional probes and default comparison results. The complete assessment is in `provenance.json`. The mapping also exposes decisions in each property's `storage` object. Treat the output as sensitive, including any auxiliary tables.

## Declarations and constraints

- The profile reads explicit property attributes and inline string annotations named StoreType, StoreTypeName, ColumnType, DatabaseType or DbType. It retains conflicting names in the report. SQL Server and Azure SQL type candidates based on the selected engine and EDM domain are labeled inferred. Only observed and compatible declarations can change the DDL.
- Character declarations such as `NCHAR(18)` and `NVARCHAR(MAX)` can use TEXT affinity. Compatible integer aliases can retain INTEGER affinity. SQLite type names are quoted. A store name alone does not impose a length constraint or imply padding.
- Tables using non-core declarations replace STRICT with explicit nullable `typeof` checks on all stored columns. Tables with generated comparison columns or STRICT ANY storage keep native declarations. The compiler retains the existing EDM checks for lengths, ranges, precision, enum domains and Boolean 0/1 values where supported. See `source_constraints`, `target_constraints`, `edm_range` and the existing feature coverage report. Target storage checks apply after SQLite affinity conversion.
- Exact decimals, including integral decimals wider than signed 64 bits, use base-ten TEXT. Bind strings or use the decimal codec. Native numeric casts and arithmetic can round values. For exact comparisons use the optional Python helpers in `odatasql.sqlite.decimals`. The signed Edm.Int64 domain fits SQLite INTEGER. An out-of-domain Int64 is invalid input.
- Dates and times use the existing text codecs. UTC ordering and lexical timestamp ordering can differ. See `odatasql.sqlite.temporal`. Decimal and temporal keys and references use canonical forms for joins. For supported entity sets, `original_values` in the profile maps auxiliary tables back to their owners. Their `k0`, `k1` and subsequent columns follow primary key order. Each `source_<column>` contains the corresponding decoded value as text before key normalization, including an explicit offset or decimal scale when supplied. This preserves values rather than raw JSON bytes.
- Binary payloads use BLOBs. Text preserves whitespace, normalization and supplied padding. NULL, an empty string and an empty BLOB remain distinct.

## Comparisons and portability

The default comparison is BINARY. With [probes](behavior.md), the profile can use NOCASE on eligible unindexed string fields of the sampled entity when case compares equal, accents and trailing spaces compare unequal, and the mixed-case ordering test agrees. Keys, foreign keys and annotated properties remain conservative. Literal evidence cannot establish an individual source column's collation. NOCASE folds ASCII only and treats embedded NUL as a terminator.

For optional query-time Unicode case folding on a Python connection, call `odatasql.engines.sqlite.register_text_comparison(db, ignore_accents=True, ignore_padding=True)` and use `COLLATE ODATA_UNICODE` in a query. Both optional switches default to false. The comparison uses Unicode decomposition and case folding. It cannot reproduce every locale. The generated schema has no dependency on this function or any extension.

Use SQLite 3.38 or later in browsers and enable the required pragmas from the mapping on every writer. Read Int64 through a bigint-capable binding or use `CAST("Id" AS TEXT)` before returning it to JavaScript. Keep decimals and timestamps as strings until an exact parser is available. Avoid converting them through JavaScript Number or Date when precision matters.
