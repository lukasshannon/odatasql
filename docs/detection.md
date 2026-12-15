# Identify a likely source database

Install the current checkout with `python -m pip install .`. Detection reads a local EDMX or an existing capture. It uses the same verified XML inputs as compilation and makes no requests. Try the bundled model first.

```sh
odatasql detect examples/catalog-v4/metadata.edmx
odatasql detect examples/catalog-v4/metadata.edmx --format json
odatasql detect examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml
```

The catalog does not identify its database. Expect an unknown framework and the SQLite fallback with confidence `none`. A successful SQLite compilation tells you which database can run the generated SQL. It cannot identify the service's original database.

## Reports and overrides

Save standalone reports from an existing capture with shell redirection.

```sh
odatasql detect capture --format json > provenance.json
odatasql detect capture --format markdown > provenance.md
odatasql detect capture --engine sqlserver --dialect postgresql
odatasql compile capture --engine sqlserver --dialect sqlite --out recipe
```

- `detect` defaults to Markdown. Use `--metadata-uri` and repeatable `--reference URI FILE` as for [offline compilation](external-schemas.md).
- `--engine` overrides the source choice. `--dialect` independently selects a planned target. With no dialect, detection follows the selected source. Names are `sqlserver`, `azure-sql`, `postgresql`, `mysql`, `mariadb`, `oracle`, `hana` and `sqlite`. Planning produces no DDL. Use `reconstruct` for [SAP HANA](hana.md), [Oracle](oracle.md), [MySQL or MariaDB](mysql.md), [PostgreSQL](postgresql.md), [SQL Server or Azure SQL](sqlserver.md), or [SQLite](sqlite-profile.md).
- `compile` always generates SQLite. It accepts `--engine` for provenance and only `sqlite` for `--dialect`. Read `mapping.json` → `provenance` and **Engine provenance** in `schema.md` or `schema.html`. The four recipe filenames, SQL and storage conventions are unchanged.
- `populate` and `fetch` include an updated assessment in the completed database's sibling `.report.json`. This includes signals from actual page reads. It leaves the original capture and any earlier recipe unchanged. The accessibility check `populate --probe` retains its existing purpose.

During reconstruction, `target_policy` is `explicit` for a requested dialect and `follow-source` for automatic selection. If subsequent traffic changes the source assessment, `initial-source` records that generation kept the original automatic target. The `overrides` fields contain only user choices. Legacy SQLite commands use `sqlite-workflow`.

The JSON keeps `detected_engine` separate from `source_engine`, `target_dialect`, `target_policy` and `overrides`. A selected source has status `observed`, `inferred`, `defaulted` or `overridden`. An observed product means the metadata explicitly named it. Even that declaration may be out of date. Check `engine_candidates` and `framework_candidates` for alternatives, weights and references to supporting or conflicting evidence. The independent `framework` decision may be unknown. No framework contributes points to a database simply because they are often deployed together.

## Evidence and scoring, version 1.0

Each observation has a stable ID, rule, location and rationale. For example, `xml/0/7/store.sqlserver` identifies node 7 of the entry document in [the source index](source.md). Capture and population observations use their channel and rule as the ID. Repeated occurrences in one channel are collapsed. Within each candidate, only the highest weight per family contributes. A hundred matching columns cannot inflate a score.

| Database clue | Points |
|---|---:|
| Explicit product declaration, such as a DatabaseEngine annotation | +100 |
| Distinctive provider or exception identifier | +50 |
| Characteristic type in a store-type annotation | +50 |
| Product signature in an HTTP header or OData error | +30 per family |
| Computed binary with fixed concurrency resembling rowversion | +10 |
| Incompatible driver when both candidates have driver evidence | −50 |
| Incompatible explicit product declaration | −100 |

The [rule registry](../odatasql/provenance/rules.py) lists the recognized indicators. For example, a store type of `datetime2(7)` supports SQL Server. An EDM timestamp alone adds no points. A `longtext` store type supports both MySQL and MariaDB equally. EF custom annotations, EF6 and EF Core assembly markers, SAP vocabulary, Apache Olingo and ASP.NET identifiers are evaluated separately. A container name ending in DbContext contributes only three points to Entity Framework.

A single declared product takes precedence, with reduced confidence for contradicting driver or store evidence. Azure SQL and SQL Server are treated as compatible, with an explicit Azure deployment taking precedence. Incompatible product declarations force a fallback. Otherwise the lead is the difference from the runner-up or zero, whichever is higher.

| Confidence | Minimum score | Minimum lead |
|---|---:|---:|
| High | 75 | 30 |
| Moderate | 40 | 15 |
| Low | 10 | 5 |

If either minimum for low confidence is missed, the engine decision defaults to SQLite. The same thresholds apply independently to frameworks, with unknown as the fallback. Ties sort by candidate name for display only. Scores are heuristic, with no statistical probability attached.

## Privacy and limits

Capture reuses existing responses, including selected response headers and buffered JSON errors. Previously saved captures can supply header evidence. Population also examines up to 32 records per page for type markers, numeric string forms, scale, offsets, fractional precision and padding. Wire formats have zero weight. Error inspection is limited to 256 KiB and five levels. Streamed accessibility probes do not download bodies for detection. No extra requests, retries, credentials or database connections are needed.

Only recognized identifiers and format categories enter the evidence report. It contains no literal values, response bodies, error text, URLs or header values. Existing raw capture files, source annotations, database contents and optional service diagnostics still need appropriate protection. Gateways, shared services, application code and serializers can all produce misleading signals. Treat the result as a starting point for review.
