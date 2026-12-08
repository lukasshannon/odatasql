"""Join CSDL declarations to the compiler's logical paths and allocated SQL names."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import chain
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import edm_children
from odatasql.sqlite import MappingReport
from odatasql.sqlite.model import Model

type StorageTarget = tuple[str, str | None]


@dataclass(frozen=True)
class MappingRow:
    """One source property and its ordered physical table or column targets."""

    source: str
    edm_type: str
    targets: tuple[StorageTarget, ...]
    note: str = ""
    occurrence: str = ""
    declaration: str = ""

    def with_collection_order(self, order: dict) -> MappingRow:
        """Link a structural collection to its position columns and explain their use."""
        if not order:
            return self
        targets = list(self.targets)
        if view := order.get("view"):
            targets.extend((view, order[key]) for key in ("index_column", "from_end_column"))
        guidance = (
            "Read positions within each collection from the linked view (0 is first, -1 is last)."
        )
        note = " ".join(filter(None, (self.note, *ordering_notes(order, guidance))))
        return replace(self, targets=tuple(targets), note=note)


@dataclass(frozen=True)
class ProjectedMember:
    """A caller-selected member at one physical occurrence of its enclosing type."""

    name: str
    edm_type: str
    path: str
    declaring_type: str
    facets: str


def projection_details(field: dict) -> str:
    """Describe the primitive representation and constraints of a projected value."""
    underlying = field.get("underlying_type")
    description = f" · Underlying type {underlying}" if underlying else ""
    return description + "".join(
        f" · {key}={value}" for key, value in sorted(field.get("facets", {}).items())
    )


def property_facets(model: Model, prop: Element) -> str:
    """Show property facets and identify facets supplied by a named primitive type."""
    names = (
        "Nullable",
        "Precision",
        "Scale",
        "MaxLength",
        "FixedLength",
        "Unicode",
        "Collation",
        "SRID",
        "DefaultValue",
    )
    declared = "".join(f" · {key}={prop.attrib[key]}" for key in names if key in prop.attrib)
    if not prop.tag.endswith("}Property"):
        return declared
    type_name = prop.attrib["Type"].removeprefix("Collection(").removesuffix(")")
    qualified = model.resolve(type_name)
    if enum := model.enums.get(qualified):
        return f"{declared} · Underlying type {enum.underlying_type.edm_name}"
    definition = model.type_definitions.get(qualified)
    if definition is None:
        return declared
    details = f"{declared} · Underlying type {definition.underlying_type.edm_name}"
    if definition.facets:
        inherited = ", ".join(
            f"{key}={definition.facets[key]}" for key in names if key in definition.facets
        )
        details += f" · From {qualified}: {inherited}"
    return details


def reference_targets(relation: dict, child: str, parent: str) -> Iterator[StorageTarget]:
    """Include the FK columns and any additional property equalities in the navigation."""
    for source, _ in relation["sql_columns"]:
        yield child, source
    for _, target in relation["sql_columns"]:
        yield parent, target
    for source, target in relation.get("inverse_sql_columns", ()):
        yield parent, source
        yield child, target
    for constraint in relation.get("value_constraints", ()):
        for member in constraint.get("members", [constraint]):
            left, right = member.get("columns", member.get("presence_columns", (None, None)))
            if left is not None:
                yield child, left
            if right is not None:
                yield parent, right


def ordering_notes(order: dict, sequence_note: str) -> Iterator[str]:
    """Explain the service's ordering guarantees and the loader's responsibility."""
    if order.get("ordered"):
        yield "The service promises stable order. " + sequence_note
    if order.get("positional_insert"):
        yield "The service supports insertion at a specified position."
    if order.get("application"):
        yield "Qualified or dynamic ordering annotations require application evaluation."


class PropertyMappings:
    """Resolve source declarations against the names allocated by the SQLite compiler."""

    def __init__(self, model: Model, report: MappingReport) -> None:
        self.model = model
        self.report = report
        self.columns: dict[tuple[str, str], list[StorageTarget]] = defaultdict(list)
        self.structured_values = {
            (field["owner_table"], field["property"]): field
            for field in report.get("structured_properties", ())
        }
        self.collections = {}
        self.recursive = {}
        self.used_complex: set[str] = set()
        self.property_notes: dict[str, list[str]] = defaultdict(list)
        for target, order in report.get("navigation_order", {}).items():
            self.property_notes[target].extend(
                ordering_notes(order, "Preserve the sequence separately for each source instance.")
            )
        for warning in report.get("constraint_nullability_warnings", ()):
            expected = "nullable" if warning["expected_nullable"] else "non-nullable"
            self.property_notes[warning["navigation"]].append(
                f"Metadata warning: {warning['property']} must be {expected} for its "
                f"constraint on {warning['referenced_property']}."
            )
        for warning in report.get("collection_nullability_warnings", ()):
            if warning["issue"] == "missing_nullable":
                message = "This collection omits Nullable, so item nullability is unspecified."
            elif warning["issue"] == "nullable_on_navigation_collection":
                message = f"Nullable={warning['value']} does not apply to collection navigation."
            else:
                continue
            self.property_notes[warning["target"]].append(f"Metadata warning: {message}")
        self.navigations = {
            path: rel for rel in report["relationships"] for path in rel["navigation_sources"]
        }
        self.column_notes: dict[tuple[str, str], list[str]] = {}
        for entity in report["entities"].values():
            for path, field in entity["properties"].items():
                self.register(entity["table"], path, (entity["table"], field["column"]))
                if field.get("notes"):
                    self.column_notes[entity["table"], path] = field["notes"]
        for col in report["collections"]:
            table = col["collection_table"]
            for member, notes in col.get("column_notes", {}).items():
                self.column_notes[table, member] = notes
            self.collections[col["owner_table"], col["property"]] = col
            self.register(col["owner_table"], col["property"], (table, None))
            for path, physical in col["columns"].items():
                self.register(table, path, (table, physical))
            recursion = col.get("recursion", {})
            for member in recursion.get("members", {}):
                self.recursive[table, "value/" + member] = col

        self.projected_members: dict[tuple[str, str], list[ProjectedMember]] = defaultdict(list)
        for owner, properties in report.get("projected_properties", {}).items():
            for name, field in properties.items():
                for location in field.get("locations", [field]):
                    parent = location["table"], location.get("owner_path", "")
                    self.projected_members[parent].append(
                        ProjectedMember(
                            name,
                            field["type"],
                            location["property_path"],
                            owner,
                            projection_details(field),
                        )
                    )

        self.subtype_navigations: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
        targets = chain(
            report.get("containment_targets", {}).values(),
            report.get("complex_navigations", {}).values(),
        )
        for target in targets:
            for location in target.get("locations", ()):
                owner, path = location["owner_table"], location["property"]
                if subtype := location.get("declaring_subtype"):
                    parent, _, name = path.rsplit("/", 2)
                    self.subtype_navigations[owner, parent].add((subtype, name))
                if "link_table" in location:
                    for key, endpoint in (
                        ("owner_columns", owner),
                        ("target_columns", target["table"]),
                    ):
                        for link_column, endpoint_column in location[key]:
                            self.register(owner, path, (location["link_table"], link_column))
                            self.register(owner, path, (endpoint, endpoint_column))
                else:
                    child, parent = target["table"], owner
                    if location["foreign_key_on"] == "owner":
                        child, parent = parent, child
                    for field in reference_targets(location, child, parent):
                        self.register(owner, path, field)
                if binding := location.get("scope_binding"):
                    self.register(owner, path, (binding["table"], binding["scope_column"]))

    def register(self, table: str, path: str, target: StorageTarget) -> None:
        """Index a storage target under its full property path and each enclosing path."""
        while path:
            self.columns[table, path].append(target)
            path = path.rpartition("/")[0]

    def storage_targets(self, table: str, path: str) -> Iterator[StorageTarget]:
        """Yield a member's columns and the item columns of its collection, when present."""
        yield from self.columns.get((table, path), ())
        if collection := self.collections.get((table, path)):
            child = collection["collection_table"]
            yield from ((child, physical) for physical in collection["columns"].values())

    def projected_rows(
        self, tables: Sequence[str], parent_path: str, source_prefix: str
    ) -> Iterator[MappingRow]:
        """Show dynamic members at the same payload paths as their declared siblings."""
        for table in tables:
            for member in self.projected_members.get((table, parent_path), ()):
                yield from self.structural(
                    source_prefix + member.name,
                    member.edm_type,
                    (table,),
                    member.path,
                    f"Caller-selected open property on {member.declaring_type}.",
                    member.facets,
                )

    def structural(
        self,
        source: str,
        edm_type: str,
        tables: Sequence[str],
        path: str,
        note: str = "",
        facets: str = "",
        declaration_path: str = "",
    ) -> Iterator[MappingRow]:
        """Follow a structural property into scalar columns, embedded members, or owned item tables."""
        for table in tables:
            if recursive := self.recursive.get((table, path)):
                member_name = path.rpartition("/")[2]
                item_columns = [(table, name) for name in recursive["columns"].values()]
                discriminator = recursive["recursion"]["member_column"]
                member = recursive["recursion"]["members"][member_name]
                row = MappingRow(
                    source,
                    edm_type + facets,
                    ((table, None), *item_columns),
                    f"Recursive items share this table. Rows for {member_name} use {discriminator} = '{member_name}'. {note}".rstrip(),
                    declaration=declaration_path,
                )
                if "root_occurrence" in member:
                    for label, order in (
                        ("children of root items", member["root_occurrence"]["order"]),
                        ("children of deeper items", member.get("order", {})),
                    ):
                        description = row.note
                        if order.get("ordered") is False:
                            description += " The service declares no stable ordering at this level."
                        yield replace(
                            row, note=description, occurrence=label
                        ).with_collection_order(order)
                else:
                    yield row.with_collection_order(member.get("order", {}))
                return
        targets = [target for table in tables for target in self.storage_targets(table, path)]
        order = {}
        for table in tables:
            collection = self.collections.get((table, path))
            if collection:
                order = collection.get("order", {})
                child = collection["collection_table"]
                if marker := collection.get("parent_presence_column"):
                    targets.append((table, marker))
                    targets.append((child, collection["owner_presence_column"]))
                    guidance = f"Collection rows require {table}.{marker} = 1."
                    note = " ".join(filter(None, (note, guidance)))
                if recursion := collection.get("recursion"):
                    guidance = (
                        f"Assign each item a positive {recursion['node_column']} unique within its owner. "
                        f"For a root item use {recursion['parent_column']} = {recursion['root_parent']} "
                        f"and an empty {recursion['member_column']}. Each child needs a larger "
                        f"{recursion['node_column']} than its parent. Use {collection['position']} "
                        "for the item's position among siblings."
                    )
                    note = " ".join(filter(None, (note, guidance)))
                tables, path = (child,), "value"
                break
        for table in tables:
            value = self.structured_values.get((table, path), {})
            if parent := value.get("parent_presence_column"):
                if marker := value.get("presence_column"):
                    guidance = f"Set {marker} to 1 only when {parent} is 1."
                else:
                    guidance = f"This value is present whenever {parent} is 1."
                note = " ".join(filter(None, (note, guidance)))
            if marker := value.get("type_column"):
                targets.append((table, marker))
                guidance = f"Store the qualified runtime type in {marker}."
                if default_type := value["default_type"]:
                    guidance += f" NULL uses {default_type}."
                else:
                    guidance += " A present value requires a concrete type."
                note = " ".join(filter(None, (note, guidance)))
        guidance_notes = dict.fromkeys(
            message for table in tables for message in self.column_notes.get((table, path), ())
        )
        note = " ".join(filter(None, (note, *guidance_notes)))
        item_type = edm_type.removeprefix("Collection(").removesuffix(")")
        qualified = self.model.resolve(item_type)
        if enum := self.report.get("enumerations", {}).get(qualified):
            targets.extend((enum["view"], col) for col in ("name", "value", "is_canonical"))
            guidance = "Store the integer value. To display a name, left join the lookup view on value and is_canonical = 1."
            if enum["is_flags"]:
                guidance += " Combine named flags with bitwise OR."
            note = " ".join(filter(None, (note, guidance)))
        yield MappingRow(
            source,
            edm_type + facets,
            tuple(dict.fromkeys(targets)),
            note,
            declaration=declaration_path,
        ).with_collection_order(order)
        declaration = self.model.elements.get(qualified)
        if declaration is None or not declaration.tag.endswith("}ComplexType"):
            return
        prefix = source + ("[]" if edm_type.startswith("Collection(") else "")
        for base in self.model.lineage(qualified, "ComplexType"):
            self.used_complex.add(base)
            for member in edm_children(self.model.elements[base]):
                if member.tag.endswith("}NavigationProperty"):
                    yield self.complex_navigation(base, member, tables, path, prefix)
                    continue
                if not member.tag.endswith("}Property"):
                    continue
                name = member.attrib["Name"]
                yield from self.structural(
                    prefix + "/" + name,
                    member.attrib["Type"],
                    tables,
                    path + "/" + name,
                    note=self.property_note(base, name),
                    facets=property_facets(self.model, member),
                    declaration_path=f"{base}/{name}",
                )

        subtype_properties = {
            (member["declaring_type"], member["name"], member["path"])
            for table in tables
            for member in self.structured_values.get((table, path), {}).get(
                "subtype_properties", ()
            )
        }
        for owner, name, member_path in sorted(subtype_properties):
            member = next(
                prop
                for prop in edm_children(self.model.elements[owner], "Property")
                if prop.attrib["Name"] == name
            )
            self.used_complex.add(owner)
            yield from self.structural(
                f"{prefix}/{owner}/{name}",
                member.attrib["Type"],
                tables,
                member_path,
                note=self.property_note(owner, name, f"Available on {owner} and its subtypes."),
                facets=property_facets(self.model, member),
                declaration_path=f"{owner}/{name}",
            )

        subtype_navigations = {
            navigation
            for table in tables
            for navigation in self.subtype_navigations.get((table, path), ())
        }
        for owner, name in sorted(subtype_navigations):
            nav = next(
                node
                for node in edm_children(self.model.elements[owner], "NavigationProperty")
                if node.attrib["Name"] == name
            )
            yield self.complex_navigation(
                owner, nav, tables, f"{path}/{owner}", f"{prefix}/{owner}"
            )

        yield from self.projected_rows(tables, path, prefix + "/")

    def complex_navigation(
        self, owner: str, nav: Element, tables: Sequence[str], path: str, prefix: str
    ) -> MappingRow:
        """Map a flattened navigation to its writable foreign-key or link-table columns."""
        name = nav.attrib["Name"]
        targets = dict.fromkeys(
            target for table in tables for target in self.columns.get((table, f"{path}/{name}"), ())
        )
        return MappingRow(
            f"{prefix}/{name}",
            nav.attrib["Type"] + property_facets(self.model, nav),
            tuple(targets),
            self.property_note(owner, name, "Related entities are stored in their target table."),
            declaration=f"{owner}/{name}",
        )

    def property_note(self, owner: str, name: str, note: str = "") -> str:
        """Include declaration warnings wherever this property appears in the model."""
        return " ".join(filter(None, (note, *self.property_notes.get(f"{owner}/{name}", ()))))

    def navigation(self, owner: str, prop: Element) -> MappingRow:
        """Resolve either navigation direction to its stored foreign key or association table."""
        name = prop.attrib["Name"]
        relation = self.navigations.get(owner + "." + name)
        typ = prop.get("Type")
        if typ is None:
            association = self.model.elements[self.model.resolve(prop.attrib["Relationship"])]
            end = next(
                e
                for e in edm_children(association, "End")
                if e.attrib["Role"] == prop.attrib["ToRole"]
            )
            typ = end.attrib["Type"]
            if end.attrib["Multiplicity"] == "*":
                typ = f"Collection({typ})"
            typ += f" · Multiplicity={end.attrib['Multiplicity']}"
        typ += property_facets(self.model, prop)
        if relation is None:
            return MappingRow(
                name,
                typ,
                (),
                self.property_note(owner, name, "No compiled relationship."),
                declaration=f"{owner}/{name}",
            )
        entities = self.report["entities"]
        fields: list[StorageTarget] = []
        if "link_table" in relation:
            for pairs in relation["link_columns"].values():
                fields.extend((relation["link_table"], col) for col, _ in pairs)
            note = (
                "This property reaches related rows from either end of the association table."
                if relation.get("self_partner")
                else "Navigation through the association table."
            )
        else:
            child = entities[relation["dependent"]]["table"]
            parent = entities[relation["principal"]]["table"]
            fields.extend(reference_targets(relation, child, parent))
            note = f"Foreign key from {child} to {parent}."
            if relation.get("self_partner"):
                note += " Each linked row must point back through this property."
        for join in relation.get("navigation_source_joins", {}).get(owner + "." + name, ()):
            note += f" Join {join['table']} to {join['parent_table']} on the listed key columns."
            for source_column, parent_column in join["columns"]:
                fields.append((join["table"], source_column))
                fields.append((join["parent_table"], parent_column))
        if action := relation.get("subtype_delete_actions", {}).get(owner + "." + name):
            note += f" Deleting a {owner} applies OnDelete={action} to this navigation."
        if rule := relation.get("subtype_cardinality", {}).get(owner + "." + name):
            bound = "exactly one" if rule["multiplicity"] == "1" else "at most one"
            note += f" SQLite checks for {bound} related row at commit."
            fields.extend((rule["table"], column) for column in rule["columns"])
        return MappingRow(
            name,
            typ,
            tuple(dict.fromkeys(fields)),
            self.property_note(owner, name, note),
            declaration=f"{owner}/{name}",
        )

    def entity_storage(self, name: str) -> tuple[list[StorageTarget], str]:
        """Link the write tables and any local identity required across the inheritance chain."""
        entities = self.report["entities"]
        targets: list[StorageTarget] = [(table, None) for table in entities[name]["write_tables"]]
        note = ""
        if entities[name].get("local_identity_column"):
            for owner in self.model.lineage(name):
                entity = entities[owner]
                if identity := entity.get("local_identity_column"):
                    targets.append((entity["table"], identity))
            note = "Bind the same stable, nonempty text identifier in the listed local identity columns."
        return targets, note

    def resource_row(self, resource: str, entry: dict) -> MappingRow:
        """Map a named resource to its write tables, origin and singleton binding."""
        entity = self.report["entities"][entry["entity_type"]]
        targets, identity_note = self.entity_storage(entry["entity_type"])
        notes = [identity_note] if identity_note else []
        description = entry["kind"] + " · " + entry["entity_type"]
        notes.extend(
            ordering_notes(entry.get("order", {}), "Preserve the sequence when loading this set.")
        )
        if scope := entity.get("set_column"):
            targets.extend((table, scope) for table in entity["write_tables"])
            if entry["kind"] == "EntitySet":
                notes.append(f"Set {scope} to {entry['origin']}.")
            else:
                notes.append(
                    f"Use the existing entity's {scope} when binding a known row. "
                    f"For an independent singleton, set {scope} to {entry['declaration']}."
                )
        if binding := entry.get("singleton_binding"):
            table = binding["table"]
            targets.append((table, binding["slot_column"]))
            targets.extend((table, col) for col, _ in binding["key_columns"])
            description += " · " + ("nullable" if entry["nullable"] else "non-nullable")
            notes.append("An empty binding table means the singleton has not been loaded.")
            if entry["nullable"]:
                notes.append(
                    "For an explicit null, store one binding row with all target columns null."
                )
        return MappingRow(resource, description, tuple(targets), " ".join(notes))

    def choice_targets(self, entity: str, rows: list[MappingRow]) -> Iterator[MappingRow]:
        """Link compatible Choice columns to the codes and translations captured for this entity."""
        choices = self.report.get("choices", {})
        storage = choices.get("storage", {}).get(entity, {})
        for row in rows:
            location = storage.get(row.source)
            if location is None or "type_mismatch" in location:
                yield row
                continue
            targets = (
                *row.targets,
                (choices["values_table"], "value"),
                (choices["labels_table"], "language"),
                (choices["labels_table"], "label"),
            )
            yield replace(row, targets=targets)

    def entity_properties(self) -> Iterator[tuple[str, list[MappingRow]]]:
        """Yield the structural, navigation and stream paths exposed by each entity type."""
        for name, entity in self.report["entities"].items():
            tables = entity["write_tables"]
            rows: list[MappingRow] = []
            for owner in self.model.lineage(name):
                for prop in edm_children(self.model.entities[owner]):
                    if prop.tag.endswith("}Property"):
                        key = prop.attrib["Name"]
                        note = f"Inherited from {owner}." if owner != name else ""
                        rows.extend(
                            self.structural(
                                key,
                                prop.attrib["Type"],
                                tables,
                                key,
                                self.property_note(owner, key, note),
                                property_facets(self.model, prop),
                                declaration_path=f"{owner}/{key}",
                            )
                        )
                    elif prop.tag.endswith("}NavigationProperty"):
                        rows.append(self.navigation(owner, prop))
            rows.extend(self.projected_rows(tables, "", ""))
            if media := entity.get("media_stream"):
                rows.append(
                    MappingRow(
                        "$value", "Default media stream", ((media["table"], media["value_column"]),)
                    )
                )
            if self.report.get("choices"):
                rows = list(self.choice_targets(name, rows))
            yield name, rows

    def groups(self) -> Iterator[tuple[str, list[MappingRow]]]:
        """Yield declarations and their storage rows, grouped by qualified source name."""
        for name, rows in self.entity_properties():
            storage, identity_note = self.entity_storage(name)
            yield name, [MappingRow(name, "Entity type", tuple(storage), identity_note), *rows]

        for owner, properties in self.report.get("projected_properties", {}).items():
            rows = []
            for name, field in properties.items():
                locations = field.get("locations", [field])
                projection_targets = tuple(
                    dict.fromkeys(
                        target
                        for location in locations
                        for target in self.storage_targets(
                            location["table"], location["property_path"]
                        )
                    )
                )
                note = (
                    "Caller-selected open property."
                    if locations
                    else "No stored instance of this open type."
                )
                rows.append(
                    MappingRow(
                        name, field["type"] + projection_details(field), projection_targets, note
                    )
                )
            yield owner + " · projected properties", rows

        for name, declaration in self.model.elements.items():
            if declaration.tag.endswith("}ComplexType") and name not in self.used_complex:
                rows = [
                    MappingRow(
                        p.attrib["Name"],
                        p.get("Type", "") + property_facets(self.model, p),
                        (),
                        self.property_note(
                            name, p.attrib["Name"], "No storage location in this recipe."
                        ),
                    )
                    for p in edm_children(declaration)
                    if p.tag.endswith(("}Property", "}NavigationProperty"))
                ]
                if rows:
                    yield name, rows

        for relation in self.report["relationships"]:
            name = relation["id"]
            association = self.model.elements.get(name)
            if association is None or not association.tag.endswith("}Association"):
                continue
            ends = " ↔ ".join(
                f"{end.attrib['Role']} ({end.attrib['Type']}, {end.attrib['Multiplicity']})"
                for end in edm_children(association, "End")
            )
            if "link_table" in relation:
                targets = [
                    (relation["link_table"], column)
                    for pairs in relation["link_columns"].values()
                    for column, _ in pairs
                ]
            else:
                entities = self.report["entities"]
                child = entities[relation["dependent"]]["table"]
                parent = entities[relation["principal"]]["table"]
                targets = list(reference_targets(relation, child, parent))
            yield name, [MappingRow(name, "Association · " + ends, tuple(dict.fromkeys(targets)))]

        for name, enum in self.report.get("enumerations", {}).items():
            kind = "Flags enumeration" if enum["is_flags"] else "Enumeration"
            enum_storage: list[StorageTarget] = [(enum["view"], None)]
            enum_storage.extend((field["table"], field["column"]) for field in enum["columns"])
            rows = [
                MappingRow(
                    name,
                    f"{kind} · {enum['underlying_type']}",
                    tuple(enum_storage),
                    "" if enum["members"] else "This declaration has no named members.",
                )
            ]
            rows.extend(
                MappingRow(member, f"Enum member · {value}", ((enum["view"], "value"),))
                for member, value in enum["members"].items()
            )
            yield name, rows
        for name, container in self.report["entity_containers"].items():
            rows = []
            for resource, entry in container["resources"].items():
                if "table" in entry:
                    rows.append(self.resource_row(resource, entry))
            if rows:
                yield name, rows
