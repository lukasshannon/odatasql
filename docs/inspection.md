# Inspect OData metadata

Run `odatasql inspect metadata.edmx --tag EntityType --name Item` to search local EDMX.

The OData inspector lists declared entity sets and singletons across all schemas, with each resource’s container, name, declared type (`type`), and namespace-qualified entity type (`entity_type`). For example, a catalog declaration of `E.Item` maps to `Example.Item`. Use the case-sensitive tag and name filters to locate individual declarations. When given a capture directory, the OData inspector verifies the XML against the capture manifest if present. Its output includes `capture_status` for running or interrupted captures. Pass an XML file directly to inspect an edited copy. The inspector runs offline.

See [open work](../TODO.md) for outstanding query semantics and schema fidelity tasks.
