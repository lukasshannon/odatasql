# Version history

## 1.1.0

Capture and population accept custom headers, secure header input, and opt-in Requests environment settings. Fetch combines capture and population with a single credential prompt. Population supports request pacing and budgets, bounded retry, entity-set filters, per-set rollback, explicit foreign-key repair, JSON reports, and database replacement with a backup. The default still aborts on an entity-set failure.

Population can start from local EDMX paired with a service URL. The loader supports v3 JSON Light and verbose paging and preserves double slashes in service routes. Recipe mappings retain the legacy identity-key annotation. The new diff command compares tables, columns and relationships across models, captures and recipes.

## 1.0.0

ODataSQL combines read-only OData service discovery with an offline SQLite compiler. It generates typed entity tables, relationship constraints, a mapping report and schema diagrams. The release includes examples for both legacy associations and modern navigation properties, plus automated checks that exercise captures, compilation and SQLite writes.

Development established the EDM primitive codecs and relational storage first. Later work broadened relationship and schema-reference support, added property-level HTML reports, improved capture diagnostics, and verified wheel installation and offline compilation in CI.
