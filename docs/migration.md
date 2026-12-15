# Moving from v1.2.1 to engine-aware snapshots

## Keep an existing pipeline

Existing SQLite users can keep their commands and databases. The source checkout adds detection and reconstruction. No in-place database upgrade is required. The original `compile` SQL is regression-tested byte for byte on the four bundled models. Existing mapping consumers should ignore unfamiliar fields. Keep using `entities`, `relationships` and `required_pragmas` for legacy SQLite recipes.

To evaluate the new workflow, install the checkout in a separate Python 3.12+ environment. Use SQLite 3.38 or newer. Keep the old capture, recipe and database together until the replacement passes your checks. Generate each comparison in a new directory.

```sh
python -m pip install .
odatasql compile examples/catalog-v4/metadata.edmx --out build/original
odatasql detect examples/catalog-v4/metadata.edmx --format json
odatasql reconstruct examples/catalog-v4/metadata.edmx --dialect sqlite --out build/enriched
```

Compare the two HTML files. The enriched database may have additional provenance and original-key tables, alternative declarations and comparison settings. Use [the SQLite profile](sqlite-profile.md) to interpret them. Exact decimal text avoids binary floating-point rounding. Lexical order, collation, arithmetic and browser handling of 64-bit integers need separate consideration.

## Choose a target

Detection ranks metadata and captured signals. Explicit product declarations carry more weight than indirect clues. Weak or conflicting evidence can select SQLite by default. The score ranks support and is not a probability. Review [confidence and weights](detection.md). Use `--engine` to supply a known source and `--dialect` to pin the destination. Always specify the destination in repeatable automation.

| Dialect | Optional Python extra for loading | Destination and recovery |
|---|---|---|
| [sqlite](sqlite-profile.md) | None | New local database with `--with-data`. Use SQLite integrity and foreign-key checks. |
| [sqlserver or azure-sql](sqlserver.md) | `sqlserver` plus ODBC | New schema in the connected database. SQL Server Developer covers local T-SQL testing. |
| [postgresql](postgresql.md) | `postgresql` | New schema in an existing UTF-8 database. |
| [mysql or mariadb](mysql.md) | `mysql` | New case-sensitive database. DDL can survive failed data loading. |
| [oracle](oracle.md) | `oracle` | Existing empty dedicated owner. DDL commits separately and identities advance after row commit. |
| [hana](hana.md) | `hana` | New case-sensitive schema. Use a licensed tenant and a transactional connection. |

The compiler resolves the XML once into a common relational layout. Each native profile chooses column domains, inspects observed values, aligns linked keys and renders its own SQL. It can widen a whole column to preserve a single exceptional value. The verification layer compares the destination catalog and decoded rows to a disk-backed key index. A metadata-only run generates empty tables and cannot establish whether service records fit.

## Move data

This example uses only bundled source files until the load step. Supply a PostgreSQL database with permission to create a schema named `messages`.

```sh
python -m pip install ".[postgresql]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect postgresql --schema messages --out build/messages
odatasql load build/messages --prompt-connection
odatasql verify build/messages --prompt-connection
```

Use `--connection-stdin` to pipe a secret from a credential manager. Never log it. For disposable local checks use `load --test-container` on supported targets. See [integration requirements](development.md#cross-engine-checks) for Docker, drivers and license flags.

For an authorized service, replace the fictional root and select a fresh destination.

```sh
odatasql capture --service-url https://example.org/odata/ --mode full --prompt-token --out build/capture
odatasql reconstruct build/capture --with-data --dialect postgresql --schema inventory --prompt-token --page-size 100 --delay 1 --max-requests 1000 --out build/inventory
```

- Supply a capture, a local EDMX or a direct `--service-url`. A capture uses its stored root. Pair a standalone model with a root to read live rows. Repeat `--reference URI FILE` for missing schema documents.
- Choose live `--with-data` or native `--rows DIRECTORY`. The latter requires a complete UTF-8 JSONL file per entity set, including empty sets. A capture alone does not archive the service records.
- Use HTTPS. Prefer `--prompt-token`, `--token-stdin`, `--prompt-header` or `--header-stdin` for secrets. Reserve repeatable `--header` for public values. See [authentication and proxy options](capture.md). Pagination, delay and request limits apply to service reads. Retries consume the budget.
- `--probe` adds bounded read-only comparisons. `--probe-budget` defaults to 12 and shares the remaining request budget. Only use `--probe-errors` with permission to send an invalid selection. See [probe interpretation](behavior.md).

## Read a native recipe

| Artifact | Interpretation |
|---|---|
| `mapping.json` | `dialect`, `schema`, `with_data`, `tables`, `resources`, `relationships`, `collections`, `enumerations`, `unresolved_relationships`, `limitations`, `input_sha256` and output `sha256` describe the snapshot. |
| `source` in the mapping | Versioned original XML index. Follow column `declarations` to document and node indexes. [Source and SQLite storage contract](source.md) |
| `tables[name]` | Row count, ordered primary key, unique constraints, foreign keys and columns. Each column records its path, EDM type, primitive, facets, nullability, identity, proposed and final types, evidence, alternatives and limits. Generated fields may have no XML declaration. |
| `provenance.json` and `provenance.md` | Detection and column decisions. Observed source hints may conflict. Inferred domains follow the EDM model. Defaulted choices fill a gap. Fallbacks preserve values outside the proposed domain. An empty alternatives list means the profile identified no other candidate. |
| `schema.html` and `schema.md` | Human-readable schema, evidence and source annotations. |
| `schema.sql`, `data.sql`, `constraints.sql`, `reconstruct.sql` | Loader fragments and a standalone script. Use the engine guide for execution order and transaction requirements. |
| `values.jsonl` | Private expected values for comparison, including key values. Keep this file with the recipe. |
| `verification.json` and `verification.md` | Operation, pass status, structural issues, expected and actual counts, missing and unexpected rows, cells checked, equivalent spellings, mismatches, advisory behavior results and unverified properties. |

Run only trusted recipes in directories protected from concurrent changes. New recipes hash the standalone script as well as the three loader fragments and comparison file. Earlier native recipes without a standalone hash retain fragment checks. Checksums do not authenticate the mapping. Scripts and comparison files contain data. Reports omit row values but preserve model names and metadata annotations, which may themselves be confidential.

## Decide whether to switch

A repeated native load against an existing destination verifies it without appending or replacing rows. Use a fresh schema for a changed snapshot. Check `passed`, compare expected set coverage and review unresolved relationships, column fallbacks and behavior differences separately. Keep the old database available until dependent queries pass. To roll back, point consumers back to it.

Native row extraction needs unambiguous closed, keyed root sets with complete structural fields. Singletons, inheritance, navigation link tables and some nested collections require another data source. SQLite population has its own [model and partial-load limits](populate.md). Use schema-only generation when extraction cannot represent the service. Neither metadata nor a successful comparison proves the original indexes, triggers, defaults, permissions, collation, application rules or a consistent source transaction across pages.
