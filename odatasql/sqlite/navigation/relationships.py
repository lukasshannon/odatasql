"""Translate OData referential constraints and delete actions into SQLite constraints."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING

from odatasql.edm import Binary, Boolean, Decimal, Double, Guid, Integer, Single, String
from odatasql.sqlite.model import Relation
from odatasql.sqlite.storage.columns import (
    CANONICAL_KEY_TYPES,
    literal,
    names,
    property_type,
    q,
    reference_default,
    reference_property,
)
from odatasql.sqlite.storage.joined_keys import participating_tables
from odatasql.sqlite.storage.resources import SET_COLUMN
from odatasql.sqlite.storage.structured import complex_components, constraint_paths

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model
    from odatasql.sqlite.storage.identifiers import SqlNames


def infer_key_columns(
    relation_name: str, principal: Table, dependent: Table, keys: Iterable[str]
) -> list[tuple[str, str]]:
    """Allocate dependent columns for target key members missing from the CSDL constraint."""
    pairs = []
    for key in keys:
        new = dependent.relationship_column_names.claim(
            relation_name + "_" + principal.column_names[key]
        )
        pairs.append((new, key))
        dependent.props[new] = reference_property(principal.props[key])
        dependent.column_names[new] = new
    return pairs


def relationship_fields(
    model: Model, rel: Relation, principal: Table, dependent: Table
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    """Keep target-row identity separate from additional CSDL value equalities."""
    keys = []
    values = []
    covered = set()
    identity_fields = set(rel.pairs)
    for child, parent in rel.equalities():
        if child in dependent.complex_nodes and parent in principal.complex_nodes:
            values.append((child, parent))
            continue
        # A previously inferred SQL column cannot fulfill a declared CSDL property path.
        if (
            child not in dependent.structural_paths
            or child not in dependent.props
            or parent not in principal.structural_paths
            or parent not in principal.props
        ):
            raise ValueError(f"{rel.name}: unresolved constraint property {child} -> {parent}")
        child_type = model.resolve(dependent.props[child].attrib["Type"])
        parent_type = model.resolve(principal.props[parent].attrib["Type"])
        if child_type != parent_type:
            raise ValueError(f"{rel.name}: incompatible field types for {child} and {parent}")
        if (child, parent) in identity_fields and parent in principal.key and parent not in covered:
            covered.add(parent)
            keys.append((child, parent))
        else:
            values.append((child, parent))
    missing = [field for field in principal.key if field not in covered]
    if rel.association_roles and rel.pairs and (values or any(k != SET_COLUMN for k in missing)):
        raise ValueError(
            f"{rel.name}: legacy association must reference the complete principal key"
        )
    inferred = infer_key_columns(rel.name, principal, dependent, missing)
    return inferred + keys, values, inferred


def comparison_column(model: Model, table: Table, field: str, *, dependent: bool = False) -> str:
    """Encode OData equality in a generated column used by a composite FK."""
    primitive, _, facets = property_type(model, table.props[field])
    if not (
        primitive in (Binary, Boolean, Double, Guid, Single, String, *CANONICAL_KEY_TYPES)
        or primitive is not None
        and issubclass(primitive, Integer)
    ):
        raise ValueError(
            f"{table.name}.{field}: non-key referential equality is unsupported for "
            f"{table.props[field].get('Type')}"
        )
    physical = table.column_names[field]
    name = "@match/" + physical
    # A BLOB has a different SQLite storage class than any valid integer or text.
    # Binary properties use an integer sentinel instead, preserving empty BLOBs.
    sentinel = "0" if primitive is Binary else "X''"
    c = q(physical)
    expression = f"coalesce({c}, {sentinel})"
    floating = primitive in (Single, Double)
    has_nan = floating or (
        primitive is Decimal and facets.get("Scale", "").strip().lower() == "floating"
    )
    cases = []
    if floating:
        cases.extend(["WHEN '-0' THEN 0", "WHEN 'INF' THEN 1e999", "WHEN '-INF' THEN -1e999"])
    if has_nan and dependent:
        # NaN never matches, even another NaN. Give child NaNs a BLOB value
        # that no parent produces. A field can serve both roles in one model.
        name = "@dependent-match/" + physical
        cases.append("WHEN 'NaN' THEN X'01'")
    # Reuse the same comparison across constraints. A companion relationship
    # can request this spelling for an independent, writable foreign key.
    if name not in table.comparison_names:
        physical_name = table.relationship_column_names.claim(name)
        table.comparison_names[name] = physical_name
        if cases:
            expression = f"CASE {c} {' '.join(cases)} ELSE {expression} END"
        table.comparison_columns[physical_name] = (
            f"{q(physical_name)} ANY AS ({expression}) VIRTUAL"
        )
        table.references.add(field)
    return table.comparison_names[name]


def presence_column(table: Table, guard: str | None) -> str:
    """Return a presence column for comparing required and optional complex values."""
    if guard is not None:
        return guard
    name = "@always-present"
    table.comparison_columns[name] = f"{q(name)} INTEGER AS (1) VIRTUAL"
    return name


def value_columns(
    model: Model, principal: Table, dependent: Table, parent: str, child: str, item: dict
) -> Iterator[tuple[str, str]]:
    """Yield the column pairs that compare two properties and record their physical mapping."""
    if child not in dependent.complex_nodes:
        item["columns"] = [dependent.column_names[child], principal.column_names[parent]]
        yield comparison_column(model, dependent, child, dependent=True), comparison_column(
            model, principal, parent
        )
        return

    left = complex_components(model, dependent, child)
    right = complex_components(model, principal, parent)
    if left.keys() != right.keys() or any(left[p][0] != right[p][0] for p in left):
        raise ValueError(
            f"{dependent.name}.{child} and {principal.name}.{parent}: incompatible complex member shapes"
        )
    item["members"] = members = []
    for path, (domain, field) in left.items():
        target = right[path][1]
        member: dict[str, object] = {"path": path.lstrip("/")}
        members.append(member)
        if domain is None:
            member["presence_columns"] = [field, target]
            if field is not None or target is not None:
                yield presence_column(dependent, field), presence_column(principal, target)
        else:
            # Scalar components always identify a stored field on each end.
            assert field is not None and target is not None
            member["columns"] = [dependent.column_names[field], principal.column_names[target]]
            yield comparison_column(model, dependent, field, dependent=True), comparison_column(
                model, principal, target
            )


def guarded_reference_column(table: Table, relationship: str, column: str, guard: str) -> str:
    """Null one foreign-key component when the source navigation is absent."""
    name = table.relationship_column_names.claim(f"@reference/{relationship}")
    expression = f"CASE WHEN {q(guard)} THEN {q(column)} END"
    table.comparison_columns[name] = f"{q(name)} ANY AS ({expression}) VIRTUAL"
    return name


def constrain_related_values(
    model: Model,
    principal: Table,
    dependent: Table,
    keys: list[tuple[str, str]],
    values: list[tuple[str, str]],
    reference_columns: list[str],
) -> list[dict]:
    """Add foreign keys that check additional property equalities on the identified target row."""
    groups: list[dict[str, str]] = []
    report = []
    for child, parent in values:
        item = {"dependent": child, "principal": parent}
        report.append(item)
        for source, target in value_columns(model, principal, dependent, parent, child, item):
            # SQLite can mispair columns if a parent index repeats a name.
            # Every group includes the complete identity, so each compares
            # values on exactly the same related row.
            for group in groups:
                if group.get(target, source) == source:
                    group[target] = source
                    break
            else:
                groups.append({target: source})
    for group in groups:
        targets = names([*(principal.column_names[p] for _, p in keys), *group])
        sources = names([*reference_columns, *group.values()])
        unique = f"UNIQUE ({targets})"
        if unique not in principal.constraints:
            principal.constraints.append(unique)
        dependent.constraints.append(
            f"FOREIGN KEY ({sources}) REFERENCES {q(principal.name)} ({targets})"
        )
    return report


def require_partner_reference(
    rel: Relation,
    principal: Table,
    dependent: Table,
    keys: list[tuple[str, str]],
    guard: str | None,
    shared: set[str],
) -> list[tuple[str, str]]:
    """Require a partner row when its navigation is mandatory or supplies a complete key.

    The forward FK is unique for one-to-one navigations. Referencing it in reverse
    proves a row points back, and the forward value checks prove it is the right row.
    Deferral lets the principal and its partner be loaded in the same transaction.
    """
    required = rel.dependent.multiplicity == "1"
    natural_key = [key for key in dependent.key if key != SET_COLUMN]
    by_key = {
        key: [field for field, target in rel.partner_pairs if target == key] for key in natural_key
    }
    conditions = [q(guard)] if guard is not None else []
    if not required:
        if not natural_key or not all(by_key.values()):
            return []
        # Any supplied spelling for a component identifies its value. Once linked,
        # every declared equality on that component must hold.
        groups = [
            "(" + " OR ".join(f"{q(principal.column_names[f])} IS NOT NULL" for f in fields) + ")"
            for fields in by_key.values()
        ]
        complete = " AND ".join(groups)
        exclusive = {f for fields in by_key.values() for f in fields if f not in shared}
        if (
            len(by_key) > 1
            and exclusive
            and all(principal.props[f].get("Nullable") != "false" for f in exclusive)
        ):
            absent = " AND ".join(
                f"{q(principal.column_names[f])} IS NULL" for f in sorted(exclusive)
            )
            principal.constraints.append(f"CHECK (({absent}) OR ({complete}))")
        conditions.append(complete)

    source = [principal.column_names[parent] for _, parent in keys]
    target = [dependent.column_names[child] for child, _ in keys]
    if conditions:
        # SQLite skips the FK when any component is NULL. Guard one component
        # and retain every other part of the key, including entity-set identity.
        name = principal.relationship_column_names.claim("@partner/" + rel.name)
        expression = f"CASE WHEN {' AND '.join(conditions)} THEN {q(source[0])} END"
        principal.comparison_columns[name] = f"{q(name)} ANY AS ({expression}) VIRTUAL"
        source[0] = name
    return deferred_partner_fk(principal, source, dependent, target)


def require_reciprocal_reference(
    table: Table, foreign_key: list[str], key: list[str]
) -> list[tuple[str, str]]:
    """Require a stored A-to-B reference to match a B-to-A row in the same table."""
    # A shared key component can occur on both sides, for example TenantId.
    # Keep each equality once, including every component of the entity-set identity.
    pairs = dict.fromkeys(
        [*zip(foreign_key, key, strict=True), *zip(key, foreign_key, strict=True)]
    )
    source = [left for left, _ in pairs]
    target = [right for _, right in pairs]
    return deferred_partner_fk(table, source, table, target)


def deferred_partner_fk(
    referencing: Table, source: list[str], referenced: Table, target: list[str]
) -> list[tuple[str, str]]:
    """Install an exact reverse lookup that can be satisfied by the end of the transaction."""
    for i, column in enumerate(target):
        if column in target[:i]:
            # A single dependent property can constrain two different principal key
            # members. SQLite needs distinct parent index columns to match the FK.
            alias = referenced.relationship_column_names.claim("@partner-key/" + column)
            referenced.comparison_columns[alias] = f"{q(alias)} ANY AS ({q(column)}) VIRTUAL"
            target[i] = alias
    unique = f"UNIQUE ({names(target)})"
    if unique not in referenced.constraints and set(target) != {
        referenced.column_names[k] for k in referenced.key
    }:
        referenced.constraints.append(unique)
    referencing.constraints.append(
        f"FOREIGN KEY ({names(source)}) REFERENCES {q(referenced.name)} ({names(target)}) DEFERRABLE INITIALLY DEFERRED"
    )
    return list(zip(source, target, strict=True))


def root_delete_statement(
    model: Model, tables: dict[str, Table], target: str, source_clause: str, where: str
) -> str:
    """Delete the matching target's root row, translating a subtype key when necessary."""
    lineage = [tables[t] for t in reversed(tuple(model.lineage(target)))]
    root = lineage[-1]
    chain = participating_tables(lineage, (root,))
    joins = [source_clause]
    for i, (child, parent) in enumerate(zip(chain, chain[1:]), start=1):
        on_parent = " AND ".join(
            f"t{i-1}.{q(child.column_names[k])} = t{i}.{q(parent.column_names[k])}"
            for k in parent.key
        )
        joins.append(f"JOIN {q(parent.name)} AS t{i} ON {on_parent}")
    root_keys = [root.column_names[k] for k in root.key]
    selected = ", ".join(f"t{len(chain)-1}.{q(key)}" for key in root_keys)
    targets = f"SELECT {selected} {' '.join(joins)} {where}"
    return f"DELETE FROM {q(root.name)} WHERE ({names(root_keys)}) IN ({targets});"


def install_entity_cascade(
    model: Model,
    tables: dict[str, Table],
    source: Table,
    target: str,
    columns: Sequence[tuple[str, str]],
    trigger_names: SqlNames,
    relationship: str,
) -> None:
    """Delete each matching derived entity at its root, preserving its full storage identity."""
    target_table = tables[target]
    match = " AND ".join(f"t0.{q(child)} = OLD.{q(parent)}" for child, parent in columns)
    statement = root_delete_statement(
        model, tables, target, f"FROM {q(target_table.name)} AS t0", "WHERE " + match
    )
    trigger = trigger_names.claim("@entity-cascade/" + relationship)
    source.add_delete_trigger(
        f"CREATE TRIGGER {q(trigger)} AFTER DELETE ON {q(source.name)} BEGIN\n    {statement}\nEND;"
    )


def install_link_delete_action(
    model: Model,
    tables: dict[str, Table],
    source: str,
    target: str,
    bridge_name: str,
    source_pairs: list[tuple[str, str]],
    target_pairs: list[tuple[str, str]],
    action: str,
    trigger_names: SqlNames,
) -> None:
    """Check the live endpoints or cascade to their root entity rows."""
    target_table = tables[target]
    deleted_key = "(SELECT " + ", ".join("OLD." + q(parent) for _, parent in source_pairs) + ")"
    incident = f"({names(child for child, _ in source_pairs)}) = {deleted_key}"
    bridge = q(bridge_name)
    # Aliases keep OLD unambiguous even for a target entity named Old. Join
    # through inherited storage keys, including subtypes of keyless bases.
    on_target = " AND ".join(f"links.{q(child)} = t0.{q(parent)}" for child, parent in target_pairs)
    source_clause = f"FROM {bridge} AS links JOIN {q(target_table.name)} AS t0 ON {on_target}"
    link_keys = ", ".join(f"links.{q(child)}" for child, _ in source_pairs)
    where = f"WHERE ({link_keys}) = {deleted_key}"
    source_table = tables[source]
    if action == "None":
        # Check before an inverse reset can unlink a row referencing itself.
        # A dangling link to an already-deleted source is not a live entity.
        trigger = q(trigger_names.claim("@link-restrict/" + bridge_name))
        message = literal(f"{source}: cannot delete with related {target} entities")
        source_table.add_delete_trigger(
            f"CREATE TRIGGER {trigger} BEFORE DELETE ON {q(source_table.name)} "
            f"WHEN EXISTS (SELECT 1 {source_clause} {where}) BEGIN\n    SELECT RAISE(ABORT, {message});\nEND;"
        )
        return
    delete_target = root_delete_statement(model, tables, target, source_clause, where)
    trigger = q(trigger_names.claim("@link-cascade/" + bridge_name))
    # AFTER makes an already-deleted entity a stopping point on cyclic paths.
    source_table.add_delete_trigger(
        f"CREATE TRIGGER {trigger} AFTER DELETE ON {q(source_table.name)} BEGIN\n"
        f"    {delete_target}\n"
        f"    DELETE FROM {bridge} WHERE {incident};\nEND;"
    )


def reset_values(
    model: Model,
    table: Table,
    fields: Iterable[str],
    use_defaults: bool,
) -> tuple[dict[str, str | None], list[str]]:
    """Resolve scalar defaults and SQL predicates that protect required complex values."""
    defaults = {}
    required_conditions = []
    for field in fields:
        if field in table.complex_nodes:
            # No complex DefaultValue is defined. Null the object as a unit,
            # including nested presence markers, without applying leaf defaults.
            if field + "/@present" not in table.props:
                guard = table.complex_nodes[field].presence_column
                required_conditions.append("1" if guard is None else q(guard))
            for path in constraint_paths(table, field):
                if path in table.props:
                    defaults[path] = "0" if path.endswith("/@present") else None
        else:
            defaults[field] = reference_default(model, table.props[field]) if use_defaults else None
    return defaults, required_conditions


def reset_statements(
    table: Table,
    defaults: dict[str, str | None],
    required_conditions: list[str],
    where: str,
    relation_name: str,
) -> list[str]:
    """Apply the reset to matching rows, respecting enclosing complex-property presence."""
    assignments = []
    for field, value in defaults.items():
        guard = table.presence_guards.get(field)
        if value is not None and guard is not None:
            value = f"CASE WHEN {q(guard)} = 1 THEN {value} END"
        assignments.append(f"{q(table.column_names[field])} = {value or 'NULL'}")
    statements = []
    if required_conditions:
        present = " OR ".join(required_conditions)
        message = literal(f"{relation_name}: cannot reset a required complex value to null")
        statements.append(
            f"SELECT RAISE(ABORT, {message}) WHERE EXISTS "
            f"(SELECT 1 FROM {q(table.name)} AS reset_target WHERE {where} AND ({present}));"
        )
    if assignments:
        statements.append(f"UPDATE {q(table.name)} SET {', '.join(assignments)} WHERE {where};")
    return statements


def install_dependent_delete(
    model: Model,
    tables: dict[str, Table],
    rel: Relation,
    pairs: list[tuple[str, str]],
    shared: set[str],
    key_table: Table,
    trigger_names: SqlNames,
    reference_columns: list[str],
) -> None:
    """Act on the live entity identified by the deleted row's complete, old foreign key."""
    principal, dependent = rel.storage_ends()
    target, source = tables[principal.type], tables[dependent.type]
    action = rel.on_dependent_delete
    keys = names(target.column_names[parent] for _, parent in pairs)
    old_values = ", ".join("OLD." + q(column) for column in reference_columns)
    where = f"({keys}) = (SELECT {old_values})"
    source_clause = f"FROM {q(target.name)} AS t0"
    qualified_keys = ", ".join("t0." + q(target.column_names[parent]) for _, parent in pairs)
    match_target = f"WHERE ({qualified_keys}) = (SELECT {old_values})"
    event = "AFTER"
    if action == "None":
        event = "BEFORE"
        message = literal(f"{rel.name}: referenced {target.name} prevents deletion")
        statements = [
            f"SELECT RAISE(ABORT, {message}) WHERE EXISTS (SELECT 1 {source_clause} {match_target});"
        ]
    elif action == "Cascade":
        statements = [
            root_delete_statement(model, tables, principal.type, source_clause, match_target)
        ]
    else:
        # Inferred FK fields locate the row but are not declared OData property equalities.
        fields = [parent for _, parent in rel.equalities() if parent not in shared]
        defaults, required_conditions = reset_values(model, target, fields, action == "SetDefault")
        # Reset an inherited key on its declaring table. Updating only the subtype's
        # copy could attach it to a different, already existing base entity.
        inherited = {
            key: defaults.pop(key)
            for key in target.key
            if key_table is not target and key in defaults
        }
        statements = reset_statements(target, defaults, required_conditions, where, rel.name)
        if inherited:
            declaring_keys = names(key_table.column_names[parent] for _, parent in pairs)
            identity = (
                f"({declaring_keys}) IN (SELECT {qualified_keys} {source_clause} {match_target})"
            )
            statements.extend(reset_statements(key_table, inherited, [], identity, rel.name))
    if statements:
        trigger = q(trigger_names.claim("@dependent-delete/" + rel.name))
        body = "\n    ".join(statements)
        source.add_delete_trigger(
            f"CREATE TRIGGER {trigger} {event} DELETE ON {q(source.name)} BEGIN\n    {body}\nEND;"
        )


def dependent_reset_values(
    model: Model,
    dependent: Table,
    pairs: list[tuple[str, str]],
    values: list[tuple[str, str]],
    shared: Collection[str],
    use_defaults: bool,
) -> tuple[dict[str, str | None], list[str], bool]:
    """Reset exclusive members and retain the resource scope only for a complete target key."""
    fields = [
        child for child, parent in [*pairs, *values] if parent != SET_COLUMN and child not in shared
    ]
    defaults, required_conditions = reset_values(model, dependent, fields, use_defaults)
    complete = all(
        defaults[child] is not None
        for child, parent in pairs
        if parent != SET_COLUMN and child in defaults
    )
    for child, parent in pairs:
        if parent == SET_COLUMN and not complete:
            defaults[child] = None
    return defaults, required_conditions, complete


def install_delete_reset(
    model: Model,
    rel: Relation,
    principal: Table,
    dependent: Table,
    pairs: list[tuple[str, str]],
    shared: Collection[str],
    values: list[tuple[str, str]],
    trigger_names: SqlNames,
) -> bool:
    """Preserve shared properties and resolve row-dependent scope and member defaults."""
    defaults, required_conditions, complete = dependent_reset_values(
        model, dependent, pairs, values, shared, rel.on_delete == "SetDefault"
    )
    if not defaults and not required_conditions:
        # No dependent property may be changed. The FK still protects the target.
        return True
    guarded = any(
        child in dependent.presence_guards and value is not None
        for child, value in defaults.items()
    )
    if not values and not shared and not guarded and not (SET_COLUMN in principal.key and complete):
        return False
    target_key = [principal.column_names[parent] for _, parent in pairs]
    foreign_key = names(dependent.column_names[child] for child, _ in pairs)
    # Resolve OLD inside a SELECT with no FROM. In the UPDATE's own scope a
    # dependent table named Old would otherwise shadow the trigger pseudo-row.
    deleted_key = "(SELECT " + ", ".join("OLD." + q(col) for col in target_key) + ")"
    where = f"({foreign_key}) = {deleted_key}"
    if principal is dependent:
        # The deleted row itself needs no reset, even if it references itself.
        where += f" AND ({names(target_key)}) <> {deleted_key}"
    prefix = "@set-default/" if rel.on_delete == "SetDefault" else "@set-null/"
    trigger = q(trigger_names.claim(prefix + rel.name))
    statements = reset_statements(dependent, defaults, required_conditions, where, rel.name)
    body = "\n    ".join(statements)
    principal.add_delete_trigger(
        f"CREATE TRIGGER {trigger} BEFORE DELETE ON {q(principal.name)} FOR EACH ROW BEGIN\n    {body}\nEND;"
    )
    return True
