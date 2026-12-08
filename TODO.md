# Open work

## Schema fidelity

- [ ] **Complete per-feature coverage.** Classify the remaining CSDL declarations and facets. Record exact source paths and the SQLite constraints or other evidence behind each classification.
- [ ] **Abstract primitive properties.** Allow a loader to select concrete storage for a property declared through an OData 4.01 type definition over `Edm.PrimitiveType`.
- [ ] **Context-dependent allowed values.** Resolve qualified, dynamic and context-specific lists where the necessary context is stored.
- [ ] **Service-defined string collations.** Map legacy `Collation` values to equivalent SQLite comparisons where possible. Verify equality, ordering and uniqueness. Use `application_collations` in `mapping.json` to identify affected columns.
- [ ] **Collection annotation targets.** Extend support to resource-relative paths starting at entity sets and singletons, casts, inherited entity storage and paths across multiple recursive branches. Verify that resource-specific ordering rules apply only to the relevant rows.
- [ ] **Recursive structured values.** Map recursive single-valued properties and cycles through multiple complex types.
- [ ] **Recursion introduced by projections.** Generate a finite relational layout when caller-supplied properties create a new cycle between complex types.

### Relationships and bindings

- [ ] **Remaining path-specific bindings.** Enforce bindings for complex subtype navigations with explicit referential constraints, complex paths through containment, recursive paths, containment destinations and inherited resource views that share an origin.
- [ ] **Complex navigation partners.** Extend inverse partners to paths through collection items, subtype casts and ancestor-owned properties. Verify both directions with metadata and companion input, including constraints declared on both ends.
- [ ] **Subtype-specific referential comparisons.** Enforce comparisons declared on the narrow end of a partnered navigation. Exercise both foreign-key and link-table storage, and verify that same-key siblings in separate sets are unaffected.
- [ ] **Containment partners narrowed by a subtype cast.** Verify reparenting, deletion and owner-scoped identity across the cast.
- [ ] **Alternate keys across navigations.** Enforce keys that traverse a navigation and keys declared on a navigation collection. Preserve collection ownership and test reassignment of the related entity. [Alternate keys](docs/storage.md#alternate-keys)
- [ ] **Additional referential value types.** Support equality for spatial and entity-valued properties, complex values with collection members, open or polymorphic types, and differing member shapes. Resolve constraints spanning joined inheritance tables.
- [ ] **Subtype cascade performance.** Benchmark deep inheritance hierarchies and high fan-out before changing how cascade targets are recorded. Preserve rollback, cycle, keyless-root and repeated-key regression coverage. [Subtype partner tests](tests/relationships/test_subtype_partners.py)

## Primitive values in SQLite queries

- [ ] **Legacy `Edm.Time` interoperability.** Establish which providers require a time-of-day range and how they interpret omitted precision before tightening the SQLite checks. [Legacy time storage](docs/types.md#legacy-local-timestamps)
- [ ] **Geographic operations and polygon winding.** Implement ellipsoidal distance and geographic predicates for supported coordinate systems, including antimeridian crossings and full-globe values. Enforce OData polygon winding where required.
