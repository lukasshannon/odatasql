# Version history

## Unreleased

Source metadata, storage decisions and engine evidence are available alongside SQLite recipes. The new `detect`, `reconstruct`, `load` and `verify` commands support independent source and target choices, optional behavioral probes and verified snapshots. [Migration and compatibility](migration.md)

## 1.2.1

Recipes now report per-feature coverage in `mapping.json` and `schema.html`. Compile with `--strict` to reject covered enforcement gaps. Errors identify each declaration path and why it cannot be enforced. [Strict compilation](storage.md#strict-compilation)

SQLite enforces the most specific applicable navigation binding on supported entity and complex casts, including properties declared only on complex subtypes and paths through containment. It checks the named target set and declared referential fields, even when different sets contain the same entity key. [Navigation set bindings](storage.md#containment-and-navigation-paths)

## 1.2.0

Full capture follows external metadata references, checks metadata routes advertised by the service or declared by an adapter, and records the results in `metadata-report.json`. The compiler verifies and uses captured XML references offline.

Population adds client-driven paging, an opt-in paging fallback on an initial HTTP 500, set probes, and per-set query options. Reports include value-free row constraint diagnostics, grouped set skips, unresolved relationship causes, timing, and opt-in sanitized service errors. The Python API emits progress events, and the CLI displays progress on stderr.

Use `--resume` to checkpoint completed sets and continue after an interruption, a rejected token, or request budget exhaustion. The loader verifies the metadata and load options before reusing completed sets. [Population guide](populate.md)

## 1.1.0

Capture and population accept custom headers, secure header input, and opt-in Requests environment settings. Fetch combines capture and population with a single credential prompt. Population supports request pacing and budgets, bounded retry, entity-set filters, per-set rollback, explicit foreign-key repair, JSON reports, and database replacement with a backup. The default still aborts on an entity-set failure.

Population can start from local EDMX paired with a service URL. The loader supports v3 JSON Light and verbose paging and preserves double slashes in service routes. Recipe mappings retain the legacy identity-key annotation. The new diff command compares tables, columns and relationships across models, captures and recipes.

## 1.0.0

ODataSQL combines read-only OData service discovery with an offline SQLite compiler. It generates typed entity tables, relationship constraints, a mapping report and schema diagrams. The release includes examples for both legacy associations and modern navigation properties, plus automated checks that exercise captures, compilation and SQLite writes.

Development established the EDM primitive codecs and relational storage first. Later work broadened relationship and schema-reference support, added property-level HTML reports, improved capture diagnostics, and verified wheel installation and offline compilation in CI.
