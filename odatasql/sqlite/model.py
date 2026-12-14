"""Read schema types and normalize associations into two ends and ordered field pairs."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any
from weakref import WeakKeyDictionary

from odatasql.schema.expressions import expression, expression_children, literal_text
from odatasql.schema.metadata import parse_metadata
from odatasql.schema.namespaces import LEGACY, edm_child, edm_children, edm_schemas, expand_alias
from odatasql.sqlite.navigation.bindings import BindingPaths
from odatasql.sqlite.sources.legacy import boolean_attribute, normalize_schema
from odatasql.sqlite.sources.references import (
    EDM,
    EDMX,
    Document,
    TargetedAnnotation,
    included_annotations,
    link_record_types,
    linked_schemas,
    unresolved_includes,
)
from odatasql.sqlite.storage.allowed_values import declarations as allowed_value_declarations

from ..csdl import VALUE_FACETS, EnumType, OnDeleteAction, TypeDefinition, validate_value_facets
from ..edm import PRIMITIVES, PrimitiveType, Stream


def multiplicity(nav: ET.Element) -> str:
    """Read the maximum cardinality and nullability of a navigation target."""
    if nav.attrib["Type"].startswith("Collection("):
        return "*"
    return "1" if nav.get("Nullable") == "false" else "0..1"


def navigation_fields(path: str, nav: ET.Element) -> list[tuple[str, str]]:
    """Resolve dependent constraint paths relative to the navigation's containing value."""
    prefix, separator, _ = path.rpartition("/")
    pairs = []
    for ref in edm_children(nav, "ReferentialConstraint"):
        child = ref.get("Property", "")
        parent = ref.get("ReferencedProperty", "")
        if not child.strip() or not parent.strip():
            missing = "Property" if not child.strip() else "ReferencedProperty"
            raise ValueError(
                f"{path or nav.get('Name')}: ReferentialConstraint requires a nonempty {missing} path"
            )
        pairs.append((prefix + separator + child, parent))
    return pairs


def association_fields(association: str, end: ET.Element) -> list[str]:
    """Read ordered property names from one end of a legacy referential constraint."""
    names = [ref.get("Name", "") for ref in edm_children(end, "PropertyRef")]
    if any(not name.strip() for name in names):
        raise ValueError(
            f"{association}: role {end.get('Role')} requires a Name on each PropertyRef"
        )
    return names


def companion_id(nav: ET.Element) -> str | None:
    """Read the unqualified relationship identifier from a single constant string expression."""
    tags = [
        tag
        for tag in edm_children(nav, "Annotation")
        if tag.get("Term") == "Semantics.RelationshipId" and "Qualifier" not in tag.attrib
    ]
    if not tags:
        return None
    if len(tags) > 1:
        raise ValueError(f"{nav.get('Name')}: duplicate Semantics.RelationshipId")
    kind, value = expression(tags[0], {"Term", "Qualifier"})
    if isinstance(value, ET.Element) and not expression_children(value):
        value = literal_text(value)
    if kind != "String" or not isinstance(value, str) or not value.strip():
        raise ValueError(f"{nav.get('Name')}: Semantics.RelationshipId requires a nonempty String")
    return value


def combined_equalities(
    forward: list[tuple[str, str]], inverse: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Keep the FK declaration first and add distinct equalities from the partner."""
    if not inverse:
        return forward
    pairs = dict.fromkeys(forward)
    pairs.update(((target, source), None) for source, target in inverse)
    return list(pairs)


@dataclass(frozen=True)
class End:
    """One typed endpoint and its declared OData multiplicity."""

    type: str
    multiplicity: str

    def __post_init__(self) -> None:
        if self.multiplicity not in ("0..1", "1", "*"):
            raise ValueError(
                f"{self.type}: invalid relationship multiplicity {self.multiplicity!r}"
            )


@dataclass
class Relation:
    """A logical association whose roles determine where the SQLite foreign key is stored."""

    name: str
    principal: End
    dependent: End
    pairs: list[tuple[str, str]]
    on_delete: OnDeleteAction | None = None
    navigation_sources: dict[str, End | None] = field(default_factory=dict)
    association_roles: dict[str, End] = field(default_factory=dict)
    link_delete_actions: dict[str, OnDeleteAction] = field(default_factory=dict)

    # A delete of the row holding the FK acts on its referenced principal.
    on_dependent_delete: OnDeleteAction | None = None

    # Constraints written on the partner run from principal to dependent.
    partner_pairs: list[tuple[str, str]] = field(default_factory=list)

    self_partner: bool = False
    subtype_cardinality: dict[str, str] = field(default_factory=dict)
    subtype_delete_actions: dict[str, OnDeleteAction] = field(default_factory=dict)

    def equalities(self) -> list[tuple[str, str]]:
        """Return distinct declared equalities in the storage FK's direction."""
        return combined_equalities(self.pairs, self.partner_pairs)

    def requires_end_swap(self) -> bool:
        """Put inferred references on the many or optional end; keep declared field direction."""
        if self.pairs:
            return False
        return self.principal.multiplicity == "*" or (
            self.principal.multiplicity == "0..1" and self.dependent.multiplicity == "1"
        )

    def storage_ends(self) -> tuple[End, End]:
        """Return the principal and dependent in their physical storage direction."""
        if self.requires_end_swap():
            return self.dependent, self.principal
        return self.principal, self.dependent

    def inferred_self_end(
        self, path: str, partner: str | None, containment: Mapping[str, str]
    ) -> End | None:
        """Orient companion ends of equal type and multiplicity without declared FK fields."""
        if partner == path:
            return None
        if partner is not None:
            prior = self.navigation_sources.get(partner)
            if prior is not None:
                # Reading a delete action may have swapped the physical FK direction.
                return self.dependent if prior is self.principal else self.principal
            if partner in containment:
                return self.principal
        if path in containment or (partner is not None and self.principal.multiplicity == "*"):
            # Put an owner's scalar reference on its row, or use one side of a
            # many-to-many bridge. The inverse navigation takes the opposite end.
            return self.dependent
        if partner is not None:
            # Equal scalar ends have no preferred FK holder. A stable choice
            # lets the two named navigations traverse it in opposite directions.
            return self.dependent if path < partner else self.principal
        return None

    def read_delete_action(
        self, declaration: ET.Element, declaring_end: End | None, *, subtype_path: str | None = None
    ) -> None:
        """Attach a declared delete action to the endpoint affected by deleting the source row."""
        delete = edm_child(declaration, "OnDelete")
        if delete is None:
            return
        action = OnDeleteAction(delete.attrib["Action"])
        if subtype_path is not None:
            self.subtype_delete_actions[subtype_path] = action
            return
        principal, dependent = self.storage_ends()
        if not self.pairs and principal.multiplicity == dependent.multiplicity == "*":
            role = "principal" if declaring_end is principal else "dependent"
            if role in self.link_delete_actions and self.link_delete_actions[role] != action:
                raise ValueError(f"{self.name}: conflicting delete actions at the {role} end")
            self.link_delete_actions[role] = action
            return
        if declaring_end is not principal:
            # With equal single-valued ends and no declared fields, either
            # table can hold the unique FK. Put it on the affected rows.
            if (
                self.pairs
                or self.on_delete is not None
                or principal.multiplicity == "*"
                or principal.multiplicity != dependent.multiplicity
            ):
                if declaring_end is not dependent:
                    raise ValueError(f"{self.name}: ambiguous starting end for delete action")
                if self.on_dependent_delete is not None and self.on_dependent_delete != action:
                    raise ValueError(f"{self.name}: conflicting delete actions on the dependent")
                self.on_dependent_delete = action
                return
            self.principal, self.dependent = dependent, principal
        if self.on_delete is not None and self.on_delete != action:
            raise ValueError(f"{self.name}: conflicting delete actions on the principal")
        self.on_delete = action


def validate_nullability(
    elements: Mapping[str, ET.Element], versions: Mapping[ET.Element, str | None]
) -> list[dict[str, str]]:
    """Validate v4 Boolean facets and report recoverable collection declaration errors."""
    warnings = []
    for owner, declaration in elements.items():
        if declaration.tag not in (EDM + "EntityType", EDM + "ComplexType"):
            continue
        for prop in declaration:
            if prop.tag not in (EDM + "Property", EDM + "NavigationProperty"):
                continue
            nullable = prop.get("Nullable")
            collection = prop.get("Type", "").startswith("Collection(")
            target = owner + "/" + prop.attrib["Name"]
            if nullable is not None:
                if nullable not in ("true", "false"):
                    raise ValueError(
                        f"{target}: invalid Nullable {nullable!r}, expected true or false"
                    )
                if collection and prop.tag == EDM + "NavigationProperty":
                    warnings.append(
                        {
                            "target": target,
                            "issue": "nullable_on_navigation_collection",
                            "value": nullable,
                        }
                    )
            elif collection and prop.tag == EDM + "Property" and versions[declaration] == "4.01":
                warnings.append({"target": target, "issue": "missing_nullable"})
    return sorted(warnings, key=lambda warning: warning["target"])


class Model:
    """Index resolved CSDL declarations, inheritance, and relationships for offline compilation."""

    def __init__(
        self,
        content: str | bytes,
        *,
        references: Mapping[str, bytes | str] | None = None,
        metadata_uri: str = "$metadata",
        captured: Mapping[str, bytes | str] | None = None,
    ) -> None:
        self.documents: dict[str, Document] = {}
        self.source_inputs: list[tuple[bytes | str, Mapping[str, str]]] = []
        self.schema_sources: dict[str, str] = {}
        root = parse_metadata(content, metadata_uri)
        self.annotations = []
        self.imported_annotations: list[TargetedAnnotation] = []
        self.unresolved_annotation_includes: list[dict] = []
        self.unresolved_includes = []
        self.missing_sources = {}
        if root.tag == EDMX + "Edmx" or references or root.find(EDMX + "Reference") is not None:
            entry = Document(metadata_uri, root)
            self.index_aliases = entry.aliases
            supplied = dict(references or {})
            automatic = captured or {}
            available = (
                {**automatic, **supplied}
                if supplied or entry.references.keys() & automatic.keys()
                else {}
            )
            if available:
                schema_versions, documents, owners = linked_schemas(entry, metadata_uri, available)
                self.aliases = {}  # Linked schemas already use fully qualified names.
            else:
                schema_versions = dict.fromkeys(entry.schemas.values(), entry.version)
                self.aliases = entry.aliases
                documents = {metadata_uri: entry}
                owners = dict.fromkeys(entry.schemas, metadata_uri)
            self.annotations = list(entry.annotations())
            self.imported_annotations, self.unresolved_annotation_includes = included_annotations(
                entry, documents, available, owners
            )
            if available.keys() - documents.keys():
                link_record_types(
                    schema_versions,
                    owners,
                    (*self.annotations, *self.imported_annotations),
                    documents,
                    available,
                )
                unused = supplied.keys() - documents.keys()
                if unused:
                    raise ValueError(f"Unused reference document: {', '.join(sorted(unused))}")
            self.unresolved_includes = unresolved_includes(documents)
            if not available:
                self.missing_sources = {
                    item["namespace"]: item["uri"] for item in self.unresolved_includes
                }
            self.source_inputs.extend(
                (available[uri], documents[uri].aliases)
                for uri in sorted(documents)
                if uri != metadata_uri
            )
            self.documents = documents
            self.schema_sources = owners
        else:
            schemas = list(edm_schemas(root))
            schema_versions = dict.fromkeys(schemas, root.get("Version"))
            self.aliases = {}
            index_namespaces = defaultdict(set)
            for schema in schemas:
                if schema.tag.startswith("{" + LEGACY):
                    for alias, namespace in normalize_schema(schema).items():
                        index_namespaces[alias].add(namespace)
                elif schema_alias := schema.get("Alias"):
                    self.aliases[schema_alias] = schema.attrib["Namespace"]
            # Companion end names have no schema context. Only unambiguous
            # aliases can be expanded there. Fully qualified ends work in all cases.
            self.index_aliases = {
                alias: next(iter(targets))
                for alias, targets in index_namespaces.items()
                if len(targets) == 1
            }
            self.index_aliases.update(self.aliases)
        self.source_inputs.insert(0, (content, self.index_aliases))
        self.schemas = list(schema_versions)
        self.type_versions = {
            element: version
            for schema, version in schema_versions.items()
            for element in edm_children(schema)
            if element.tag.endswith(("}EntityType", "}ComplexType"))
        }
        self.container_versions = {
            f"{schema.attrib['Namespace']}.{container.attrib['Name']}": version
            for schema, version in schema_versions.items()
            for container in edm_children(schema, "EntityContainer")
        }
        # Optional complex members are copied during layout. Keep their source
        # versions available without retaining the copies after compilation.
        self.default_versions = WeakKeyDictionary(
            {
                prop: version
                for schema, version in schema_versions.items()
                for declaration in edm_children(schema)
                for prop in edm_children(declaration, "Property[@DefaultValue]")
            }
        )
        self.elements: dict[str, ET.Element] = {}
        for schema in self.schemas:
            ns = schema.attrib["Namespace"]
            for node in edm_children(schema):
                if node.tag.split("}")[-1] in {
                    "EntityType",
                    "ComplexType",
                    "EnumType",
                    "TypeDefinition",
                    "Association",
                }:
                    name = ns + "." + node.attrib["Name"]
                    if name in self.elements:
                        raise ValueError(f"Duplicate declaration: {name}")
                    self.elements[name] = node
        self.type_definitions = {
            f"{schema.attrib['Namespace']}.{node.attrib['Name']}": TypeDefinition.from_element(
                node, version=version
            )
            for schema, version in schema_versions.items()
            for node in schema.findall(EDM + "TypeDefinition")
        }
        self.collection_nullability_warnings = validate_nullability(
            self.elements, self.type_versions
        )
        self.enums = {
            n: EnumType.from_element(e)
            for n, e in self.elements.items()
            if e.tag.endswith("}EnumType")
        }
        self.allowed_values, self.application_allowed_values = allowed_value_declarations(
            self, schema_versions
        )
        self.entities = {n: e for n, e in self.elements.items() if e.tag.endswith("}EntityType")}
        if not self.entities:
            if self.missing_sources:
                raise ValueError(
                    "No local entity types. Supply --reference for the required schema documents: "
                    + ", ".join(sorted(set(self.missing_sources.values())))
                )
            raise ValueError("No entity types found in the XML metadata.")

    def validate_property_type(
        self, target: str, prop: ET.Element, *, version: str | None = None
    ) -> None:
        """Check the declared domain, including collection items with a named primitive type."""
        if prop.tag != EDM + "Property":
            return
        declared = prop.attrib["Type"]
        collection = declared.startswith("Collection(") and declared.endswith(")")
        if not collection and VALUE_FACETS.isdisjoint(prop.attrib):
            return
        typ = expand_alias(declared[11:-1] if collection else declared, self.aliases)
        primitive: type[PrimitiveType] | None
        if definition := self.type_definitions.get(typ):
            primitive = definition.underlying_type
            definition.property_facets(target, typ, prop.attrib, version=version)
        else:
            primitive = PRIMITIVES.get(typ)
            if primitive is None and typ not in self.elements:
                # Resolution of an external type is required when its storage is laid out.
                return
            validate_value_facets(target, typ, prop.attrib, primitive, version=version)
        if collection and primitive is Stream:
            raise ValueError(f"{target}: a collection cannot contain {typ} stream values")

    @cached_property
    def abstract_entities(self) -> set[str]:
        """Collect the entity types that require a concrete row at commit."""
        result = set()
        for name, entity in self.entities.items():
            value = entity.get("Abstract", "false")
            if entity.tag.startswith("{" + LEGACY):
                value = boolean_attribute("Abstract", value, name)
            if value not in ("true", "false"):
                raise ValueError(f"{name}: invalid Abstract attribute {value!r}")
            if value == "true":
                result.add(name)
        return result

    @cached_property
    def structured_subtypes(self) -> dict[str, list[str]]:
        """Index direct derived types by their resolved base declaration."""
        children = defaultdict(list)
        for name, node in self.elements.items():
            if node in self.type_versions and (base := node.get("BaseType")):
                children[expand_alias(base, self.aliases)].append(name)
        return children

    def with_subtypes(self, types: Iterable[str]) -> frozenset[str]:
        """Return the named types and their known descendants in the supplied documents."""
        result = set(types)
        pending = list(result)
        while pending:
            for derived in self.structured_subtypes.get(pending.pop(), ()):
                if derived not in result:
                    result.add(derived)
                    pending.append(derived)
        return frozenset(result)

    @cached_property
    def open_types(self) -> frozenset[str]:
        """Resolve openness once for entity and complex types, including inherited declarations."""
        open_names = set()
        explicitly_closed = set()
        for name, node in self.elements.items():
            if node not in self.type_versions:
                continue
            value = node.get("OpenType")
            if value is None:
                continue
            if node.tag.startswith("{" + LEGACY):
                if node.tag.endswith("}ComplexType"):
                    raise ValueError(f"{name}: OpenType is unsupported on a legacy ComplexType")
                value = boolean_attribute("OpenType", value, name)
            if value == "true":
                open_names.add(name)
            elif value == "false":
                explicitly_closed.add(name)
            else:
                raise ValueError(f"{name}: invalid OpenType {value!r}")

        effective = self.with_subtypes(open_names)
        if conflict := explicitly_closed.intersection(effective):
            raise ValueError(f"{min(conflict)}: OpenType cannot close an open base type")
        return effective

    @cached_property
    def complex_base_types(self) -> set[str]:
        """Find complex declarations used as bases of other complex types."""
        return {
            self.resolve(e.attrib["BaseType"])
            for e in self.elements.values()
            if e.tag.endswith("}ComplexType") and "BaseType" in e.attrib
        }

    def resolve(self, name: str) -> str:
        """Expand the namespace alias of a qualified name and reject a missing source."""
        ns, _, local = name.rpartition(".")
        namespace = self.aliases.get(ns, ns)
        if namespace in self.missing_sources:
            raise ValueError(
                f"Supply --reference for {self.missing_sources[namespace]} to resolve namespace {namespace}"
            )
        return namespace + "." + local

    def lineage(self, name: str, kind: str = "EntityType") -> Iterator[str]:
        """Traverse a validated inheritance chain from its root through the supplied type."""
        chain = []
        while name:
            declaration = self.elements.get(name)
            if name in chain or declaration is None or not declaration.tag.endswith("}" + kind):
                raise ValueError(f"Invalid BaseType chain at {name} (expected {kind})")
            chain.append(name)
            base = declaration.get("BaseType")
            if not base:
                break
            name = self.resolve(base)
        return reversed(chain)

    @cached_property
    def containment_targets(self) -> dict[str, str]:
        """Index implicit entity sets by the structured type and navigation that declare them."""
        targets = {}
        for owner, declaration in self.elements.items():
            for nav in declaration.findall(EDM + "NavigationProperty[@ContainsTarget]"):
                path = f"{owner}.{nav.attrib['Name']}"
                flag = nav.attrib["ContainsTarget"]
                if flag not in ("true", "false"):
                    raise ValueError(f"{path}: ContainsTarget must be true or false")
                if flag == "true":
                    target = self.navigation_target(nav)
                    if target not in self.entities:
                        raise ValueError(f"{path}: unknown containment target entity type {target}")
                    targets[path] = target
        return targets

    def navigation_target(self, nav: ET.Element) -> str:
        """Resolve the entity type named by a scalar or collection navigation."""
        raw = nav.attrib["Type"]
        return self.resolve(raw.removeprefix("Collection(").removesuffix(")"))

    def constraint_nullability_warnings(self) -> list[dict[str, str | bool]]:
        """Compare declared v4 dependent facets with the navigation and principal facets."""
        paths = BindingPaths(self)

        def nullable(owner: str, path: str, context: str) -> bool:
            *prefix, leaf = path.split("/")
            kind = "EntityType" if owner in self.entities else "ComplexType"
            for segment in prefix:
                _, member = paths.member(owner, kind, segment, context)
                owner = self.resolve(member.attrib["Type"])
                kind = "ComplexType"
            _, prop = paths.member(owner, kind, leaf, context)
            return prop.get("Nullable") != "false"

        warnings: list[dict[str, str | bool]] = []
        for owner, declaration in sorted(self.elements.items()):
            for nav in declaration.findall(EDM + "NavigationProperty"):
                context = f"{owner}/{nav.attrib['Name']}"
                for child, parent in navigation_fields("", nav):
                    target = self.navigation_target(nav)
                    expected = nav.get("Nullable") != "false" or nullable(target, parent, context)
                    if nullable(owner, child, context) != expected:
                        warnings.append(
                            {
                                "navigation": context,
                                "property": child,
                                "referenced_property": parent,
                                "expected_nullable": expected,
                            }
                        )
        return warnings

    def relationships(self, index: dict[str, Any] | None = None) -> list[Relation]:
        """Load validated companion relationships or derive them from this CSDL model."""
        if index is not None:
            return self.indexed_relationships(index)
        return self.associations() + self.navigation_relationships()

    def indexed_relationships(self, index: dict[str, Any]) -> list[Relation]:
        """Reconcile companion endpoint roles and field pairs with the navigation declarations."""
        by_id: dict[str, Relation] = {}
        for rel in index["relationships"]:
            identifier = rel["id"]
            if identifier in by_id:
                raise ValueError(f"Duplicate companion relationship ID: {identifier}")
            ends = {}
            for end in rel["ends"]:
                qualified = end["type"]
                if qualified not in self.entities:
                    qualified = expand_alias(qualified, self.index_aliases)
                ends[end["role"]] = End(qualified, end["multiplicity"])
            if len(ends) != 2 or len(rel["ends"]) != 2:
                raise ValueError(f"{rel['id']}: expected two distinct association roles")
            first, second = ends
            if rel.get("principal") == second or rel.get("dependent") == first:
                first, second = second, first
            if rel.get("principal", first) != first or rel.get("dependent", second) != second:
                raise ValueError(f"{rel['id']}: invalid principal and dependent roles")
            by_id[identifier] = Relation(
                identifier,
                ends[first],
                ends[second],
                [(p["dependent"], p["principal"]) for p in rel["constraints"]],
            )
        # The companion supplies multiplicities for unidirectional navigations.
        # Check its identity and field mappings against the document being compiled.
        if any(
            edm_child(entity, "NavigationProperty[@Relationship]") is not None
            for entity in self.entities.values()
        ):
            raise ValueError(
                "A companion index requires typed navigation properties. Compile legacy associations from metadata."
            )
        navs, partners = self._navigation_partners()
        navigation_ids = {}
        verified = set()
        constraint_owners: dict[tuple[str, str], tuple[str, str]] = {}
        for key, nav in navs.items():
            owner, member_path = key
            identifier = companion_id(nav)
            if identifier is None and "/" in member_path and key in partners:
                # A reused complex declaration gets its occurrence ID from the entity partner.
                identifier = companion_id(navs[partners[key]])
            if identifier is None:
                raise ValueError(
                    "A companion index requires relationship IDs on navigation properties."
                )
            navigation_ids[key] = identifier
            if identifier not in by_id:
                raise ValueError(
                    f"{owner}.{nav.attrib['Name']}: unknown companion relationship ID {identifier}"
                )
            rel = by_id[identifier]
            target = self.navigation_target(nav)
            partner = partners.get(key)
            source_type = self.navigation_target(navs[partner]) if partner else owner
            if sorted((source_type, target)) != sorted((rel.principal.type, rel.dependent.type)):
                raise ValueError(f"{identifier}: companion end types disagree with metadata")
            path = ".".join(key)
            target_limit = multiplicity(nav)
            if source_type != owner and target_limit != "*":
                rel.subtype_cardinality[path] = target_limit
                target_limit = "*"  # Other instances of the base have no inverse cardinality limit.
            target_ends = [
                end
                for end in (rel.principal, rel.dependent)
                if end.type == target and end.multiplicity == target_limit
            ]
            if not target_ends:
                raise ValueError(f"{identifier}: companion multiplicity disagrees with metadata")
            fields = navigation_fields(member_path, nav)
            partner_path = ".".join(partner) if partner else None
            declaring_end: End | None
            if fields and partner and edm_child(navs[partner], "ReferentialConstraint") is not None:
                if key not in constraint_owners:
                    first = self._constraint_owner(navs, key, partner, rel)
                    other = partner if first == key else key
                    constraint_owners[key] = constraint_owners[partner] = first
                    rel.pairs = navigation_fields(first[1], navs[first])
                    rel.partner_pairs = navigation_fields(other[1], navs[other])
                verified.add(identifier)
                declaring_end = rel.dependent if constraint_owners[key] == key else rel.principal
            elif fields:
                if sorted(fields) != sorted(rel.pairs) or not any(
                    end is rel.principal for end in target_ends
                ):
                    raise ValueError(f"{identifier}: companion fields disagree with metadata")
                rel.pairs = fields  # Keep the CSDL order in SQL and in the mapping.
                verified.add(identifier)
                declaring_end = rel.dependent
            elif len(target_ends) == 1:
                declaring_end = rel.dependent if target_ends[0] is rel.principal else rel.principal
            elif rel.pairs:
                # The other self-reference end declares the FK fields.
                declaring_end = rel.principal
            else:
                declaring_end = rel.inferred_self_end(path, partner_path, self.containment_targets)
            if partner == key:
                if rel.principal.multiplicity != rel.dependent.multiplicity:
                    raise ValueError(
                        f"{identifier}: companion multiplicities disagree for a self-partner"
                    )
                rel.self_partner = True
                rel.navigation_sources[path] = None
                for declaring_role in (rel.dependent, rel.principal):
                    rel.read_delete_action(nav, declaring_role)
                continue
            if nav.get("ContainsTarget") == "true":
                owner_end = (
                    declaring_end or rel.principal
                )  # Equal self-reference ends can be ambiguous.
                if owner_end.multiplicity == "*":
                    raise ValueError(
                        f"{path}: companion multiplicity permits multiple containing owners"
                    )
            rel.navigation_sources[path] = declaring_end
            if edm_child(nav, "OnDelete") is not None:
                if declaring_end is None:
                    raise ValueError(
                        f"{identifier}: ambiguous direction for self-reference delete rule"
                    )
                rel.read_delete_action(
                    nav, declaring_end, subtype_path=path if source_type != owner else None
                )
        for source, partner in partners.items():
            if navigation_ids[source] != navigation_ids[partner]:
                raise ValueError(
                    f"Navigation partners {'.'.join(source)} and {'.'.join(partner)} "
                    "must share a companion relationship ID"
                )
        if set(navigation_ids.values()) != set(by_id) or verified != {
            r.name for r in by_id.values() if r.pairs
        }:
            raise ValueError("Relationship index coverage disagrees with metadata.")
        for relation in by_id.values():
            starts = list(relation.navigation_sources.values())
            if len(starts) > 2 or (
                len(starts) == 2
                and (relation.self_partner or (starts[0] is not None and starts[0] is starts[1]))
            ):
                paths = ", ".join(sorted(relation.navigation_sources))
                raise ValueError(
                    f"{relation.name}: conflicting companion navigation paths: {paths}"
                )
        return list(by_id.values())

    def associations(self) -> list[Relation]:
        """Translate legacy association ends, constraints, and navigation roles."""
        result = []
        navigations = defaultdict(list)
        for owner, entity in self.entities.items():
            for nav in edm_children(entity, "NavigationProperty"):
                if "Type" not in nav.attrib:
                    if not nav.get("Relationship"):
                        raise ValueError(
                            f"{owner}.{nav.attrib['Name']}: missing navigation type or association"
                        )
                    navigations[self.resolve(nav.attrib["Relationship"])].append((owner, nav))
        for name, assoc in self.elements.items():
            if not assoc.tag.endswith("}Association"):
                continue
            declarations = edm_children(assoc, "End")
            ends = {
                e.attrib["Role"]: End(self.resolve(e.attrib["Type"]), e.attrib["Multiplicity"])
                for e in declarations
            }
            if len(declarations) != 2 or len(ends) != 2:
                raise ValueError(f"{name}: expected two association ends with distinct roles")
            first, second = ends
            pairs = []
            constraints = edm_children(assoc, "ReferentialConstraint")
            if len(constraints) > 1:
                raise ValueError(f"{name}: expected at most one referential constraint")
            if constraints:
                principals = edm_children(constraints[0], "Principal")
                dependents = edm_children(constraints[0], "Dependent")
                if len(principals) != 1 or len(dependents) != 1:
                    raise ValueError(
                        f"{name}: a referential constraint requires Principal and Dependent roles"
                    )
                principal, dependent = principals[0], dependents[0]
                first, second = principal.get("Role", ""), dependent.get("Role", "")
                if {first, second} != ends.keys():
                    raise ValueError(f"{name}: constraint roles must identify opposite ends")
                dependent_keys = association_fields(name, dependent)
                principal_keys = association_fields(name, principal)
                if not dependent_keys or len(dependent_keys) != len(principal_keys):
                    raise ValueError(f"{name}: expected matching nonempty PropertyRef lists")
                pairs = list(zip(dependent_keys, principal_keys, strict=True))
            relation = Relation(name, ends[first], ends[second], pairs, association_roles=ends)
            for end in declarations:
                relation.read_delete_action(end, ends[end.attrib["Role"]])
            for owner, nav in navigations.pop(name, []):
                source, target = nav.get("FromRole"), nav.get("ToRole")
                path = f"{owner}.{nav.attrib['Name']}"
                if source == target or source not in ends or target not in ends:
                    raise ValueError(f"{path}: invalid navigation roles for association {name}")
                if ends[source].type not in self.lineage(owner):
                    raise ValueError(
                        f"{path}: source role {source} has incompatible type {ends[source].type}"
                    )
                relation.navigation_sources[path] = ends[source]
            result.append(relation)
        if navigations:
            raise ValueError(f"Unresolved navigation association: {', '.join(sorted(navigations))}")
        return result

    def _navigation_partners(
        self,
    ) -> tuple[dict[tuple[str, str], ET.Element], dict[tuple[str, str], tuple[str, str]]]:
        """Pair navigation declarations after verifying the reciprocal targets and their inheritance."""
        navs = {}
        for owner, declaration in self.elements.items():
            if declaration.tag == EDM + "ComplexType":
                invalid = declaration.find(EDM + "NavigationProperty[@Partner]")
                if invalid is not None:
                    raise ValueError(
                        f"{owner}.{invalid.attrib['Name']}: a complex type navigation cannot declare Partner"
                    )
            if owner not in self.entities:
                continue
            for nav in edm_children(declaration, "NavigationProperty"):
                if "Type" not in nav.attrib:
                    continue  # Legacy navigation uses association roles.
                key = (owner, nav.attrib["Name"])
                if multiplicity(nav) == "*" and edm_child(nav, "ReferentialConstraint") is not None:
                    raise ValueError(
                        f"{owner}.{key[1]}: collection navigation cannot declare field constraints"
                    )
                if key in navs:
                    raise ValueError(f"Duplicate navigation property: {owner}.{key[1]}")
                navs[key] = nav

        partners: dict[tuple[str, str], tuple[str, str]] = {}
        paths = None
        for key, nav in list(navs.items()):
            if "Partner" not in nav.attrib:
                continue
            partner = (self.navigation_target(nav), nav.attrib["Partner"])
            if "/" in partner[1]:
                if paths is None:
                    paths = BindingPaths(self)
                partner, inverse = paths.partner(*partner, ".".join(key))
                if (
                    multiplicity(inverse) == "*"
                    and edm_child(inverse, "ReferentialConstraint") is not None
                ):
                    raise ValueError(
                        f"{'.'.join(partner)}: collection navigation cannot declare field constraints"
                    )
                navs[partner] = inverse
            if partner not in navs:
                raise ValueError(
                    f"Unresolved navigation partner: {'.'.join(key)} -> {'.'.join(partner)}"
                )
            reverse_target = self.navigation_target(navs[partner])
            if reverse_target not in self.lineage(key[0]):
                raise ValueError(
                    f"Navigation partner {'.'.join(partner)} has incompatible target {reverse_target}"
                )
            if "/" in partner[1] and reverse_target != key[0]:
                raise ValueError(
                    f"{'.'.join(key)}: complex partner requires subtype-specific storage"
                )
            if partners.get(key, partner) != partner or partners.get(partner, key) != key:
                raise ValueError(
                    f"Conflicting navigation partners: {'.'.join(key)} and {'.'.join(partner)}"
                )
            partners[key] = partner
            partners[partner] = key
        for key, partner in partners.items():
            nav, inverse = navs[key], navs[partner]
            if self.navigation_target(inverse) == key[0]:
                continue
            if self.navigation_target(nav) != partner[0]:
                raise ValueError(
                    f"{'.'.join(key)}: partners narrowed at both ends require conditional storage"
                )
            path = ".".join(key)
            if edm_child(nav, "ReferentialConstraint") is not None:
                raise ValueError(
                    f"{path}: field constraints on a subtype partner require conditional comparison"
                )
            if nav.get("ContainsTarget") == "true" or inverse.get("ContainsTarget") == "true":
                raise ValueError(
                    f"{'.'.join(key)}: containment across a subtype partner requires conditional storage"
                )
        self._validate_containment_partners(navs, partners)
        return navs, partners

    def _validate_containment_partners(
        self,
        navs: Mapping[tuple[str, str], ET.Element],
        partners: Mapping[tuple[str, str], tuple[str, str]],
    ) -> None:
        """Check parent navigation cardinality and inheritance before choosing FK storage."""
        by_type: dict[str, list[str]] = defaultdict(list)
        explicit_v40_by_root: dict[str, list[str]] = defaultdict(list)
        for source, inverse in partners.items():
            if navs[source].get("ContainsTarget") != "true":
                continue
            name = ".".join(inverse)
            parent_count = multiplicity(navs[inverse])
            if parent_count == "*":
                raise ValueError(f"{name}: a containment partner must be single-valued")
            root = next(self.lineage(self.navigation_target(navs[source])))
            recursive = next(self.lineage(source[0])) == root
            if recursive and parent_count == "1":
                raise ValueError(f"{name}: a recursive containment partner must be nullable")
            if not recursive and parent_count == "0..1":
                raise ValueError(f"{name}: a nonrecursive containment partner must be non-nullable")

            declaring_type = inverse[0]
            # CSDL 4.0 restricts explicit Partner attributes across the whole
            # hierarchy. 4.01 checks every paired navigation along each chain.
            if self.type_versions[self.entities[declaring_type]] == "4.0":
                if "Partner" not in navs[inverse].attrib:
                    continue
                explicit_v40_by_root[root].append(name)
            by_type[declaring_type].append(name)

        for entity in by_type:
            chain = [name for base in self.lineage(entity) for name in by_type.get(base, ())]
            if len(chain) > 1:
                raise ValueError(
                    f"{entity}: multiple containment partners in inheritance chain: {', '.join(chain)}"
                )
        for root, names in explicit_v40_by_root.items():
            if len(names) > 1:
                raise ValueError(
                    f"{root}: multiple containment partners in OData 4.0 hierarchy: {', '.join(sorted(names))}"
                )

    def _constraint_owner(
        self,
        navs: Mapping[tuple[str, str], ET.Element],
        first: tuple[str, str],
        second: tuple[str, str],
        indexed: Relation | None = None,
    ) -> tuple[str, str]:
        """Choose the FK direction for two constrained partners, honoring an explicit index."""
        candidates = []
        for key, partner in ((first, second), (second, first)):
            nav = navs[key]
            target = self.navigation_target(nav)
            if target != partner[0]:
                raise ValueError(
                    f"{'.'.join(key)}: two constrained partners across a cast require subtype-specific storage"
                )
            fields = navigation_fields(key[1], nav)
            if indexed is not None:
                inverse = navigation_fields(partner[1], navs[partner])
                combined = combined_equalities(fields, inverse)
                if (
                    indexed.dependent != End(key[0], multiplicity(navs[partner]))
                    or indexed.principal != End(target, multiplicity(nav))
                    or sorted(indexed.pairs) not in (sorted(fields), sorted(combined))
                ):
                    continue
            # Prefer a declaration that identifies the target row using its natural key.
            keys = {
                ref.attrib["Name"]
                for base in self.lineage(target)
                for ref in edm_children(self.entities[base], "Key/PropertyRef")
            }
            covered = keys.intersection(right for _, right in fields)
            candidates.append((not (keys and covered == keys), -len(covered), key))
        if not candidates:
            raise ValueError(
                f"{indexed.name if indexed else first}: companion fields disagree with metadata"
            )
        return min(candidates)[2]

    def navigation_relationships(self) -> list[Relation]:
        """Pair partner navigations and infer storage ends for OData v4 relationships."""
        result = []
        navs, partners = self._navigation_partners()
        seen = set()
        for key, nav in navs.items():
            if key in seen:
                continue
            owner, label = key
            target = self.navigation_target(nav)
            partner_key = partners.get(key)
            pairs = navigation_fields(label, nav)
            partner = None
            inverse = []
            if partner_key is not None:
                partner = navs[partner_key]
                if self.navigation_target(partner) != owner:
                    continue  # Build from the partner that names the full target type.
                inverse = navigation_fields(partner_key[1], partner)
                if inverse and (not pairs or self._constraint_owner(navs, key, partner_key) != key):
                    continue
                seen.add(partner_key)
            seen.add(key)
            target_end = End(target, multiplicity(nav))
            # Each target instance can belong to at most one containing instance,
            # even when the model omits a navigation back to its owner.
            owner_limit = "0..1" if ".".join(key) in self.containment_targets else "*"
            inverse_limit = multiplicity(partner) if partner is not None else owner_limit
            subtype_partner = partner_key is not None and partner_key[0] != target
            source_end = End(owner, "*" if subtype_partner else inverse_limit)
            relation = Relation(
                owner + "." + label,
                target_end,
                source_end,
                pairs,
                partner_pairs=inverse,
                self_partner=partner_key == key,
            )
            relation.navigation_sources[".".join(key)] = source_end
            relation.read_delete_action(nav, source_end)
            if partner_key is not None and partner is not None:
                if subtype_partner and inverse_limit != "*":
                    relation.subtype_cardinality[".".join(partner_key)] = inverse_limit
                relation.navigation_sources[".".join(partner_key)] = (
                    target_end if partner_key != key else None
                )
                relation.read_delete_action(
                    partner,
                    target_end,
                    subtype_path=".".join(partner_key) if subtype_partner else None,
                )
            result.append(relation)
        return result
