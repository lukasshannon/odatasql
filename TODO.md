# Open work

## Population backlog

### Reading entity sets

- [x] **Client-driven paging.** Use `--page-size N` and repeatable `--page-size-for REGEX=N` to request ordered offset pages. Follow any server continuations for the remaining pages. Stop if a repeated page shows the service is ignoring `$skip`.
- [x] **Fallback to client-driven paging.** Use `--on-server-error retry-paged` to retry a set with 100 rows per page after an initial unpaged HTTP 500. The report lists attempted fallbacks.
- [x] **Probe mode.** Use `odatasql populate --probe` to request `$top=1` from each selected set and report HTTP statuses without writing a database. Probes and retries share a request budget.
- [x] **Per-set query options.** Use `--query-options FILE` to apply `$filter`, `$select`, and `$orderby` by entity set. Shape-changing options such as `$expand` and `$apply` are rejected.

### Reporting

- [x] **Constraint failures without values.** Reports show the table, columns, constraint kind, and page and row position for NOT NULL, CHECK, UNIQUE, FOREIGN KEY, and length failures. Use `--on-row-error {skip-set,skip-row}` to select a policy. The report counts skipped rows by constraint.
- [x] **Skipped sets by cause.** The report and CLI summary group skips by cause and count HTTP failures by status.
- [x] **Opt-in sanitized service errors.** Use `--report-service-errors` to report the OData error code and a bounded first message line with credentials and common data literals redacted. The option defaults to off.
- [x] **Unresolved relationship causes.** The report identifies the source set, exclusion or failure, and HTTP status when available.
- [x] **Timing.** Reports separate pacing, retry waits, and HTTP response time for the run and each attempted set.

### Progress and interruption

- [x] **Python progress callback.** `populate(progress=callable)` emits phase and set starts, pages read with row counts, set outcomes, retry waits, and the start of integrity checks.
- [x] **CLI progress.** The CLI shows the work order and an estimate before reading. It updates a status line on terminals and emits periodic lines when redirected. Failures and retries get separate lines.
- [x] **Resume.** Use `--resume` to commit completed sets to a staging database and continue after interruption, HTTP 401, or budget exhaustion. The loader rejects mismatched metadata or population options and restarts an interrupted set from its first page.

### Tests

- [x] **Simulated service.** Offline fixtures cover paging fallback, ignored `$skip`, a required `$filter`, mixed HTTP failures, and row constraints.
- [x] **Report contents.** Offline fixtures check that constraint and service-error reports omit the supplied row values, tokens, and header values.
- [x] **Resume.** Offline tests compare an uninterrupted run with resumed databases after interruption between sets and mid-set, HTTP 401, and request budget exhaustion.
- [x] **Progress events.** Offline tests verify event order, terminal updates, and redirected file output.

## Public service compatibility

The [example index](examples/README.md) identifies live and offline models. OData Demo v2 now captures and compiles with its May 2007 EDM namespace. OData Demo v3 compiles with its declared variable SRIDs. The v4 endpoint uses the v3 spelling and retains a diagnostic. Keep the Northwind v4 floating-point key diagnostic and the offline TripPin navigation-binding cast regression. Keep online probes outside the offline pytest suite.

## After the V1 checkpoint

- Use strict compilation and the report's unclassified entries to identify declarations that still need rule-specific evidence.
- For subtype cascades, benchmark deep hierarchies and high fan-out before changing the snapshot layout. Keep the rollback, cycle, keyless-root and repeated-key cases in `tests/relationships/test_subtype_partners.py` as regression coverage.

## Resume notes for the next review

Single-valued self-partners now require a reciprocal row even for inferred or scoped keys. `tests/relationships/test_partner_constraints.py` exercises three-cycle rejection, atomic pairing and unlinking, and cascade and null resets. `tests/relationships/test_navigation_partners.py` checks independent companion IDs, multiplicity validation and named inverse directions. See the subtype partner cases below for inverse targets declared on an ancestor.

The side-by-side HTML now shows open-property projections under their owning entities, including inherited, nested and collection-item paths. See `tests/output/test_html_view.py` for distinct links when one open type occurs at several paths. Recursive collection members link to the common item columns and identify the branch discriminator.

The offline linker validates named dependencies even after loading their whole schema. Capture and compilation check EDMX reference selectors. Tests in `tests/model/test_external_references.py` and `tests/model/test_external_annotations.py` cover missing types, unused annotation files, and an alternate key selected by the entry despite an inapplicable dependency selector.

The compiler and local metadata inspector now resolve declaration names in their enclosing EDM namespace. The tests in `tests/model/test_extension_namespaces.py` compare SQL, mapping data, and HTML for equivalent models with and without extension elements. They also exercise offline references and writes to a complex collection in SQLite.

- Entity partner paths through inline complex values now share SQL storage in both directions. See `BindingPaths.inline_partner`, `Model._navigation_partners`, and `tests/relationships/test_complex_partners.py`. The tests use the same complex type at two paths, check both metadata declaration orders and companion-index compilation, and assert the inverse query and presence checks in SQLite.
- Both ends of a one-to-one navigation can now declare referential constraints. `Model._constraint_owner` selects a physical FK direction, `Relation.equalities` preserves the comparisons from both ends, and `require_partner_reference` checks required or fully identified inverse rows at commit. See `tests/relationships/test_partner_constraints.py` for symmetric self-references, repeated and scoped composite keys, nullable complex values, companion orientation, and rollback.
- A subtype collection can now partner a scalar or collection navigation to its base type. `tests/relationships/test_subtype_partners.py` checks all declaration orders, companion ends, declared FK fields, repeated keys across sets, an entity cast supplied by an external schema, and the transition from a keyless base to a keyed subtype. The report and HTML expose every table join needed for the subtype traversal.
- Scalar subtype partners now enforce optional and required cardinality at commit. The generated lookup checks the complete set-scoped identity and follows intermediate translations from natural keys to local ancestor keys. The SQLite tests in `tests/relationships/test_subtype_partners.py` exercise replacing an assignment, promotion to a subtype, reparenting a keyed row, self-references, rollback and direct writes to the auxiliary table.
- Subtype-specific `None`, `SetNull`, `SetDefault`, and `Cascade` now use the declaring subtype’s identity. Start with `odatasql/sqlite/navigation/subtype_deletes.py` and the SQLite cases in `tests/relationships/test_subtype_partners.py`. These cover direct and inherited deletion, same-key siblings in separate sets, an inverse cascade, and a required self-reference across a keyless base. Ordinary cascades to joined targets delete the root row. See `root_delete_statement` and `tests/relationships/test_dependent_deletes.py`.
- The remaining subtype-specific rules are referential comparisons declared on the narrow end and containment. The cascade regression tests include opposite actions across a shared target, a keyless base, and statement rollback. Exercise both metadata and companion input, both FK and bridge storage, and verify the same-key sibling survives. The compiler currently diagnoses these declarations.
- Continue with partner paths through collection items and casts inside complex paths. A collection requires projecting each item identity back to the owning entity. For a cast or a property stored on an ancestor, enforce the pair only on the applicable subtype's rows. Cover compatible inverse targets declared on an ancestor, including relationships with constraints on both ends. Exercise metadata-only and companion compilation and verify both directions in `schema.html`.
- Run the [development checks](docs/development.md#development-checks) over every tracked Python file, including test fixtures and command-line tools. Built-in CSDL constructors are typed class methods. The SQLite aggregate registrations have narrowly scoped exceptions for the sqlite3 stub's integer-only return annotation. Keep the decimal and float query tests when revisiting those exceptions.

For the readability check, run Black, Ruff and mypy on every tracked Python file using the commands in the README. The HTML and Mermaid renderers share `ForeignKey.column_marks` for composite-key numbering. Regenerate `examples/catalog-v4/metadata.edmx` into a temporary directory and compare `schema.sql`, `mapping.json`, `schema.html` and `schema.md` with `examples/catalog-v4/recipe` to verify the published catalog.

Built-in CSDL declarations now expose their child lists as ordinary typed properties. The constructor, child-order and runtime type-inspection regressions are in `tests/model/test_edm.py`. Running `mypy --follow-imports=silent odatasql/csdl.py` reports no errors in that module. The EDM primitive module now passes mypy with the CSDL, model, and relationship modules. Point and EWKT codecs share the SRID facet and expose their respective coordinate and text representations. Regression tests in `tests/types/test_point_defaults.py` and `tests/types/test_spatial_ewkt.py` cover both binding and reading. Scalar column defaults now return `SQLiteValue`. The compiler reads OData 4 temporal signs before checking fractional precision and selecting ordinary or key storage. See `tests/types/test_temporal_identity.py` for actual SQLite inserts. Structured values now have a typed mapping for their owner, presence column and spatial reference. The namespace index and offline linker pass the scoped mypy check. The companion index now compares constraint pairs independently of their listing order, then emits the metadata order. The remaining partner work covers subtype-specific and collection-item paths.

An earlier review aligned namespace resolution in capture and compilation. `odatasql/schema/metadata.py` builds the document-wide namespace and reference tables. `inventory()` in `odatasql/capture/generic.py` and `Document` in `odatasql/sqlite/sources/references.py` both use them. Legacy `Using` declarations still take their scope from the declaring schema. Regression cases in `tests/model/test_container_inventory.py` cover invalid aliases, duplicate namespaces and reference URIs, and a valid alias that matches the first segment of a longer namespace. The valid case writes to two SQLite tables and checks the allowed values for each in both declaration orders.

1. **Alternate-key expression review completed.** Ambiguous expressions previously produced a unique index on the first apparent property. The compiler now shares the CSDL expression reader with AllowedValues, rejects conflicting expressions and repeated record assignments, and keeps dynamic key expressions in the application mapping. Regression cases in `tests/storage/test_alternate_keys.py` check both the mapping and duplicate writes.
2. **Alternate-key record types.** The compiler checks both the key record and every property-reference record before installing a unique index. It resolves explicit types in the annotation document and follows each available complex base in its declaring document. An unverified type leaves that key in the application mapping. The CLI also accepts files needed solely for a selected annotation’s record type or base type. The tests in `tests/model/test_external_annotations.py` cover multi-document ancestry, omitted and cyclic bases, and unused files after qualifier filtering.
3. **Containment ownership.** Direct entity navigations now bind their URL to the complete owner key with the FK on either end. A scalar binding also checks cardinality in the root table of the target hierarchy, both when first registered and on later writes. See `tests/relationships/test_containment.py` for required and optional scalar references, keyless targets, composite owner keys, optional target replacement, and FK placement on a subtype. The compiler checks direct containment partners for root nullability, required ownership outside the hierarchy, and the number of inverse properties allowed on each inheritance chain. Companion indexes now preserve the ownership direction of an optional scalar self-reference. See `tests/relationships/test_containment_partners.py`. Generated triggers now reject direct and transitive cycles in registered scope ancestry. Multi-navigation models use the shared URL claim table to follow ownership across different relationships. See `tests/relationships/test_containment_cycles.py` for both FK placements, deferred writes, statement rollback, joined subtypes, deep chains, and deletion. Complex containment is mapped per concrete complex value, including inherited navigation declarations, separate uses on one entity, nested collections, conditional scalar requirements, declared FK properties, and recursive ownership across an item row. See `tests/relationships/test_complex_containment.py` and `odatasql/sqlite/navigation/complex_navigations.py`. Inline complex partner paths share the declared location with the entity navigation. See the resume notes for collection and subtype paths. Ordinary complex navigations now use scalar FKs or many-to-many link tables, with presence checks and unconditional named-set bindings per source path. See `tests/relationships/test_complex_navigations.py` for shared targets, nullable items, scoped keys, and cascades. The coverage report identifies specialized bindings that still require a loader. Deleting an FK-holding source now applies its declared action to the live target. See `tests/relationships/test_dependent_deletes.py` for recursive cascades, subtype keys, shared-field resets, and opposite actions. The composite-FK case in `tests/storage/test_sqlite_contracts.py` also checks that another reference can block the cascade and roll back the source deletion. To verify changes, run pytest locally and from a clean export with the optional spatial dependencies, check the staged diff for private inputs, push, and verify the remote SHA as described in `AGENTS.md`.

## Primitive values in SQLite queries

- [ ] **Legacy Edm.Time interoperability.** SQLite now enforces the duration-form syntax accepted by the codec. Explicit Precision now limits fractional digits on defaults and direct writes. Resolve the provider-specific time-of-day range and omitted precision before tightening them.

- [x] **Non-point spatial defaults.** Decode CSDL line, polygon, multi-geometry, and collection literals into EWKT defaults, including nested collections, escaped delimiters, and nullable enclosing properties.

- [x] **Decimal arithmetic and ordering.** See [decimal keys and queries](docs/types.md#decimal-keys-and-queries) for exact comparison, addition, and sum.
- [x] **Floating decimal precision.** Generated checks enforce significant digits and the decimal32, decimal64, and decimal128 format bounds.
- [x] **EWKT headers.** Enforce the declared spatial shape and SRID in SQLite and in the facet-aware Python codec, including empty shapes and dimensional qualifiers.
- [x] **Planar geometry queries.** Validate EWKT topology and query stored geometry points, polygons and collections for intersection, containment and XY distance. See [planar geometry queries](docs/types.md#planar-geometry-queries).
- [ ] **Geographic operations and polygon winding.** Implement ellipsoidal distance and geographic predicates for supported coordinate systems, including antimeridian crossings and full-globe values. Check OData polygon winding where required.
- [x] **Point defaults.** The insert helper applies a declared point default to the coordinate group and preserves explicit nulls, optional parents, and variable SRIDs.
- [x] **Temporal comparison.** See [timestamp keys and queries](docs/types.md#timestamp-keys-and-queries) for instant comparison and picosecond precision.
- [x] **Floating-point queries.** See [floating-point queries](docs/types.md#floating-point-queries) for filter predicates, ordering, sum, and average across finite values, NaN, infinities, signed zero, and SQL NULL.

## Schema fidelity

- [ ] **Abstract primitive properties.** Allow a loader to select concrete storage for a property declared through an OData 4.01 type definition over `Edm.PrimitiveType`.
- [x] **Constant allowed values.** Enforce supported scalar lists on declared properties and named types, including nulls, optional complex members, collection items and imported annotations. See [allowed values](docs/types.md#allowed-values).
- [x] **Timestamp allowed values.** Compare UTC instants across offsets, extended years and fractional seconds in stock SQLite, preserving the spelling of stored property values.
- [x] **Duration allowed values.** Enforce lists by elapsed time on inserts and updates, including equivalent units, picoseconds, signed zero and intervals beyond 64-bit arithmetic.
- [ ] **Context-dependent allowed values.** Resolve qualified, dynamic and context-specific lists where the necessary context is stored. The mapping report identifies lists requiring application evaluation.

- [x] **Dynamic properties on open entities.** Generate typed columns and owned collection tables for caller-selected properties and distinguish missing values from explicit nulls or empty collections. See [open types](docs/storage.md#open-types).
- [x] **Dynamic properties on open complex types.** Generate per-location fields for optional complex values, collection items, and nodes in declared recursive collections. See [open types](docs/storage.md#open-types).
- [ ] **Recursion introduced by projections.** Generate a finite relational layout when caller-supplied properties create a new cycle between complex types.

- [ ] **Service-defined string collations.** Map a legacy `Collation` to a verified SQLite comparison where equivalent, including equality, ordering, and uniqueness. The `application_collations` entries in `mapping.json` identify the physical columns using SQLite's default comparison and the service collation each requires.

- [ ] **Alternate keys across navigations.** Enforce keys that traverse a navigation and keys declared on a navigation collection. Preserve collection ownership and test reassignment of the related entity. See [alternate keys](docs/storage.md#alternate-keys) for joined inheritance support.

- [x] **Scalar non-key referential constraints.** Preserve target identity with a complete SQLite foreign key, and enforce additional nullable property pairs on writes to both tables. [CSDL §8.5, example 23](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_ReferentialConstraint)
- [ ] **Additional referential value types.** Support equality for spatial and entity-valued properties, complex values with collection members, open or polymorphic types, and differing member shapes. Resolve constraints spanning joined inheritance tables.

- [x] **Entity-set-scoped identity.** Independent named sets can reuse keys across inheritance, owned collections, foreign keys, and link tables. Direct set bindings constrain which rows can be related.
- [x] **Navigation binding paths.** Resolve source and target paths, check endpoint types, and expose canonical paths in the mapping report.
- [x] **Entity path set enforcement.** SQLite applies the most specific supported entity cast or containment path for bindings to named resources. Offline tests cover TripPin, overlapping set keys, subtype changes, and link tables.
- [x] **Casts through subtype-only complex properties.** Store bound properties at paths qualified by their declaring subtype. Verify named targets and reject values on a base-type row.
- [ ] **Remaining path-specific bindings.** Extend enforcement to complex subtype navigations with explicit referential constraints, complex paths through containment, recursive paths, containment destinations, and inherited resource views that share an origin. Extend complex navigation partners across collection items and subtype casts.

- [x] **Keyless singleton targets.** Store a loader-supplied local identity for OData 4.01 singleton and single-valued navigation targets without a declared key, including joined inheritance. Enforce the declared key requirement for entity sets. [CSDL keys](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Key)
- [x] **Strict mode.** Compile with `--strict` to reject covered enforcement gaps and list each source declaration path and reason before publishing a recipe.
- [ ] **Complete per-feature coverage.** Extend the report's classification to remaining declarations and facets. Use exact source paths and generated enforcement evidence.
- [x] **External CSDL type references.** The offline compiler resolves document-local aliases, relative references, and cyclic document graphs, and records the input hashes. See [external schema documents](docs/external-schemas.md#compile-with-external-schema-documents).
- [x] **External annotation groups.** Resolve `IncludeAnnotations` filters on out-of-line groups and identify the source of alternate-key constraints in the mapping report.
- [x] **Directly self-recursive complex collections.** Store each item with typed members, an owner-scoped node key, a parent reference and a sibling ordinal. Verify reconstruction, null items and cascading deletes.
- [ ] **Collection annotation targets.** Entity- and complex-type paths through inline complex properties and complex collection items now select the individual occurrence. Derived complex-type rules override base rules per term and qualifier. Extend this to paths starting at entity sets and singletons, and to casts, inherited entity storage and paths across multiple recursive branches. A path selecting an immediate recursive member of a root item has its own owner-scoped order view. Keep resource-specific promises scoped to the relevant rows. For ordered entity sets the mapping records the service promise and the loader must retain the sequence.
- [ ] **Other recursive structured values.** Map recursive single-valued properties and cycles through multiple complex types.
- [ ] **Containment.** Extend existing direct and complex containment support to partners narrowed by a subtype cast. Exercise reparenting, deletion, and owner-scoped identity across that cast.
