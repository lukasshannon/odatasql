"""CSDL declaration classes and XML attribute constructors."""

from __future__ import annotations

import builtins
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Self
from unicodedata import category
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import MODERN, edm_children

from .edm import (
    PRIMITIVES,
    Byte,
    DateTime,
    Decimal,
    Int16,
    Int32,
    Int64,
    Integer,
    PrimitiveType,
    SByte,
    Spatial,
    String,
    Temporal,
    Time,
    max_length_digits,
)

_ATTRIBUTE_BOUNDARY = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


class _AttributeConstructor:
    """Construct a CSDL declaration from the attribute names used in XML."""

    __slots__ = ()

    @classmethod
    def from_pascal(cls, /, *args: Any, **attributes: Any) -> Self:
        """Translate XML names such as MaxLength to Python constructor keywords."""
        keywords = {
            _ATTRIBUTE_BOUNDARY.sub("_", name).lower(): value for name, value in attributes.items()
        }
        return cls(*args, **keywords)


class _BatchConstructor(_AttributeConstructor):
    """Construct a sequence of declarations of the same type."""

    __slots__ = ()

    @classmethod
    def batch(cls, items: Iterable[Sequence[Any]]) -> list[Self]:
        """Construct each row using positional values and an optional final keyword dictionary."""
        instances = []
        for args in items:
            if isinstance(args[-1], dict):
                instances.append(cls(*args[:-1], **args[-1]))
            else:
                instances.append(cls(*args))
        return instances


def allows_pascal[T](cls: type[T]) -> type[T]:
    """Expose the CSDL attribute constructor on a caller-defined class."""
    setattr(cls, "from_pascal", _AttributeConstructor.__dict__["from_pascal"])
    return cls


def allows_batch[T](cls: type[T]) -> type[T]:
    """Expose the batch constructor on a caller-defined class."""
    setattr(cls, "batch", _BatchConstructor.__dict__["batch"])
    return cls


def _children_of[T](contents: Iterable[object], child_type: type[T]) -> list[T]:
    """Select direct children of one declaration type in document order."""
    return [child for child in contents if isinstance(child, child_type)]


def has_contents_filters[T](**mapping: Callable[[], type]) -> Callable[[type[T]], type[T]]:
    """Expose typed subsets of contents. Resolve child classes lazily for forward references."""

    def filtered_children(resolve_type: Callable[[], type]) -> property:
        def children(instance: Any) -> list[Any]:
            return _children_of(instance.contents, resolve_type())

        return property(children)

    def decorate(cls: type[T]) -> type[T]:
        for name, resolve_type in mapping.items():
            setattr(cls, name, filtered_children(resolve_type))
        return cls

    return decorate


# Models


class OnDeleteAction(StrEnum):
    """Action on related entities when the declaring entity is deleted (CSDL 8.6)."""

    CASCADE = "Cascade"
    NONE = "None"
    SET_NULL = "SetNull"
    SET_DEFAULT = "SetDefault"


class SimpleIdentifier(str):
    """
    A CSDL simple identifier according to the OData ABNF Unicode categories.

    (CSDL: #sec_SimpleIdentifier)
    """

    def __new__(cls, v: str) -> Self:
        """Validate the identifier length and Unicode character categories."""
        if not isinstance(v, str) or not 1 <= len(v) <= 128:
            raise ValueError(f"Not a simple identifier: {v!r}")
        first = v[0]
        if not (first == "_" or first.isalpha() or category(first) == "Nl"):
            raise ValueError(f"Not a simple identifier: {v!r}")
        if any(
            not (c.isalpha() or category(c) in {"Nl", "Nd", "Mn", "Mc", "Pc", "Cf"}) for c in v[1:]
        ):
            raise ValueError(f"Not a simple identifier: {v!r}")
        return super().__new__(cls, v)


VALUE_FACETS = frozenset({"MaxLength", "Unicode", "Precision", "Scale", "SRID"})


def validate_value_facets(
    target: str,
    type_name: str,
    attributes: Mapping[str, str],
    primitive: type[PrimitiveType] | None,
    *,
    version: str | None = None,
    inherited: Mapping[str, str] | None = None,
) -> None:
    """Check CSDL facet applicability before a structured value gets flattened."""
    allowed = primitive.csdl_facets if primitive is not None else ()
    invalid = VALUE_FACETS.intersection(attributes).difference(allowed)
    if invalid:
        raise ValueError(f"{target}: {min(invalid)} is not applicable to {type_name}")
    if version == "4.0" and attributes.get("Scale", "").strip().lower() == "floating":
        raise ValueError(f"{target}: floating Scale requires OData 4.01 or later")
    try:
        if "MaxLength" in attributes:
            max_length_digits(attributes)
        if primitive is String and "Unicode" in attributes:
            String.allows_unicode(attributes)
        if primitive is Decimal:
            Decimal.precision_scale({**(inherited or {}), **attributes})
        elif (
            primitive is not None and issubclass(primitive, Temporal) and "Precision" in attributes
        ):
            primitive.precision(attributes)
        elif primitive is not None and issubclass(primitive, Spatial) and "SRID" in attributes:
            primitive.srid_facet(attributes)
    except ValueError as exc:
        raise ValueError(f"{target}: {exc}") from exc


@dataclass(slots=True)
class TypeDefinition:
    """A named specialization of an EDM primitive with declaration-level facets (CSDL §11)."""

    name: SimpleIdentifier
    underlying_type: type[PrimitiveType]
    facets: dict[str, str]

    @classmethod
    def from_element(cls, element: Element, *, version: str | None = None) -> Self:
        """Resolve the underlying primitive and validate the facets declared in this XML element."""
        name = SimpleIdentifier(element.attrib["Name"])
        underlying = element.attrib["UnderlyingType"]
        if underlying == "Edm.PrimitiveType" and version != "4.0":
            # CSDL 4.01 clients ignore facets on this abstract underlying type.
            return cls(name, PrimitiveType, {})
        primitive = PRIMITIVES.get(underlying)
        if primitive in (None, DateTime, Time):
            raise ValueError(f"{name}: invalid type definition underlying type {underlying}")
        validate_value_facets(name, underlying, element.attrib, primitive, version=version)
        return cls(name, primitive, {k: v for k, v in element.attrib.items() if k in VALUE_FACETS})

    def property_facets(
        self,
        target: str,
        type_name: str,
        attributes: Mapping[str, str],
        *,
        version: str | None = None,
    ) -> dict[str, str]:
        """Combine declaration and property facets, rejecting duplicate facet declarations."""
        if self.underlying_type is PrimitiveType:
            return {key: value for key, value in attributes.items() if key not in VALUE_FACETS}
        if duplicate := self.facets.keys() & attributes.keys():
            raise ValueError(f"{target}: {min(duplicate)} is already specified by {type_name}")
        validate_value_facets(
            target,
            type_name,
            attributes,
            self.underlying_type,
            version=version,
            inherited=self.facets,
        )
        return {**self.facets, **attributes}


RESERVED_NAMESPACES = frozenset({"Edm", "odata", "System", "Transient"})


class SchemaNamespace(str):
    """A CSDL schema namespace of up to 511 Unicode code points."""

    def __new__(cls, value: str) -> Self:
        """Validate the namespace length, reserved names, and each dot-separated identifier."""
        if not isinstance(value, str) or len(value) > 511 or value in RESERVED_NAMESPACES:
            raise ValueError(f"Invalid or reserved schema namespace: {value!r}")
        for part in value.split("."):
            SimpleIdentifier(part)
        return super().__new__(cls, value)


def legacy_aliases(schema: Element) -> dict[str, str]:
    """Bind the schema's own alias and its immediate EDM Using declarations."""
    owner = schema.attrib["Namespace"]
    ns = schema.tag.removesuffix("Schema")
    aliases: dict[str, str] = {}
    declarations = schema.findall(ns + "Using")
    if "Alias" in schema.attrib:
        declarations.insert(0, schema)
    for declaration in declarations:
        if not declaration.get("Alias") or not declaration.get("Namespace"):
            raise ValueError(f"{owner}: alias declaration requires Alias and Namespace")
        alias = SimpleIdentifier(declaration.attrib["Alias"])
        target = declaration.attrib["Namespace"]
        if alias in aliases or alias in ("Edm", "System"):
            raise ValueError(f"{owner}: conflicting or reserved alias {alias}")
        aliases[alias] = target
    return aliases


class Collection(list):
    """
    A collection is any number of an enclosed type with the character sequence:
    Collection( followed by the qualified name, then a closing parenthesis ).

    (CSDL: #sec_Collection)
    """


@dataclass(slots=True)
class Annotation(_AttributeConstructor):
    """
    An annotation on a model defines how to calculate a value for a term.

    (CSDL: #sec_Annotation)
    """

    term: SimpleIdentifier
    contents: list = field(default_factory=list)


@dataclass(slots=True)
class ComplexType(_BatchConstructor):
    """
    A named group of structural properties that can be reused in an entity model.

    (CSDL: #sec_ComplexType)
    """

    name: SimpleIdentifier
    contents: list[Property | Annotation] = field(default_factory=list)

    @property
    def properties(self) -> list[Property]:
        """Return structural properties declared directly on this complex type, in order."""
        return _children_of(self.contents, Property)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)


@dataclass(slots=True)
class EnumType(_BatchConstructor):
    """
    Enumeration types represent a non-empty series of related values.

    (CSDL: #sec_EnumerationType)
    """

    name: SimpleIdentifier
    contents: list[Member | Annotation] = field(default_factory=list)
    underlying_type: type[Integer] = field(default=Int32, kw_only=True)
    is_flags: bool = field(default=False, kw_only=True)

    @property
    def members(self) -> list[Member]:
        """Return this enumeration's members in declaration order."""
        return _children_of(self.contents, Member)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)

    @classmethod
    def from_element(cls, element: Element) -> Self:
        """Read integer-backed members, assigning implicit values in declaration order."""
        name = SimpleIdentifier(element.attrib["Name"])
        integer_types = {t.edm_name: t for t in (Byte, SByte, Int16, Int32, Int64)}
        underlying = element.get("UnderlyingType", "Edm.Int32")
        if underlying not in integer_types:
            raise ValueError(f"{name}: invalid enumeration underlying type {underlying}")
        flags = element.get("IsFlags", "false")
        modern = element.tag.startswith("{" + MODERN + "edm}")
        if not modern:
            flags = flags.strip(" \t\r\n")
            flags = {"1": "true", "0": "false"}.get(flags, flags)
        if flags not in ("true", "false"):
            raise ValueError(f"{name}: invalid IsFlags value {flags}")
        result = cls(name, underlying_type=integer_types[underlying], is_flags=flags == "true")
        namespace = element.tag.removesuffix("EnumType")
        nodes = element.findall(namespace + "Member")
        if modern:
            explicit = sum("Value" in node.attrib for node in nodes)
            if (
                not nodes
                or explicit not in (0, len(nodes))
                or (result.is_flags and explicit != len(nodes))
            ):
                raise ValueError(f"{name}: invalid enumeration member value declarations")
        previous = -1
        values: dict[str, int] = {}
        for node in nodes:
            member = SimpleIdentifier(node.attrib["Name"])
            raw = node.get("Value")
            if raw is not None and not re.fullmatch(r"[+-]?[0-9]+", raw.strip(" \t\r\n")):
                raise ValueError(f"{name}.{member}: invalid integer {raw!r}")
            value = result._record_member(values, member, previous + 1 if raw is None else raw)
            if modern and result.is_flags and value < 0:
                raise ValueError(f"{name}.{member}: flag members require nonnegative values")
            result.contents.append(Member(member, value))
            previous = value
        return result

    def _record_member(self, values: dict[str, int], name: str, candidate: str | int) -> int:
        """Resolve one member within the underlying integer range and preserve distinct names."""
        if name in values:
            raise ValueError(f"{self.name}: duplicate enumeration member {name}")
        try:
            value = self.underlying_type.to_sql(candidate)
        except ValueError as exc:
            raise ValueError(f"{self.name}.{name}: {exc}") from exc
        values[name] = value
        return value

    @property
    def member_values(self) -> dict[str, int]:
        """Resolve implicit enumerator values in declaration order."""
        values: dict[str, int] = {}
        previous = -1
        for member in self.members:
            candidate = previous + 1 if member.value is None else member.value
            previous = self._record_member(values, member.name, candidate)
        return values

    def to_sql(self, value: int | str) -> int:
        """Encode a decoded integer or an OData enumValue string for an INTEGER column."""
        if not isinstance(value, str):
            return self.underlying_type.to_sql(value)
        tokens = re.split(r",|%2[cC]", value)
        if len(tokens) > 1 and not self.is_flags:
            raise ValueError(f"{self.name}: only a flags enumeration accepts multiple members")
        members = self.member_values
        combined = 0
        for token in tokens:
            if token in members:
                number = members[token]
            else:
                # The enumMemberValue production uses the Edm.Int64 literal grammar
                # even when the enumeration has a narrower underlying type.
                try:
                    literal = Int64.from_literal(token)
                except ValueError as exc:
                    raise ValueError(f"{self.name}: unknown enumeration value {token!r}") from exc
                number = self.underlying_type.to_sql(literal)
            combined |= number
        return combined

    def from_sql(self, value: int) -> str:
        """Prefer a declared name, then a combination of named flags, then a number."""
        number = self.underlying_type.from_sql(value)
        members = self.member_values
        for name, bits in members.items():
            if bits == number:
                return name
        if self.is_flags:
            covered = 0
            names = []
            for name, bits in members.items():
                if bits & number == bits and bits & ~covered:
                    names.append(name)
                    covered |= bits
            if names and covered == number:
                return ",".join(names)
        return str(number)


@dataclass(slots=True)
class Member(_BatchConstructor):
    """
    Enumeration type values consist of discrete members.

    (CSDL: #sec_EnumerationTypeMember)
    """

    name: SimpleIdentifier
    value: int | None = None
    contents: list[Annotation] = field(default_factory=list)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)


@dataclass(slots=True)
class Property(_BatchConstructor):
    """
    A structural property is one or more Primitive/Complex/Enumeration types.

    (CSDL: #sec_StructuralProperty)
    """

    name: SimpleIdentifier
    type: builtins.type[PrimitiveType | ComplexType | EnumType] | Collection
    contents: list[Annotation] = field(default_factory=list)
    nullable: bool | None = field(default=None, kw_only=True)
    max_length: int | None = field(default=None, kw_only=True)
    precision: int | None = field(default=None, kw_only=True)
    scale: int | None = field(default=None, kw_only=True)
    unicode: bool = field(default=True, kw_only=True)
    default_value: PrimitiveType | None = field(default=None, kw_only=True)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)


@dataclass(slots=True)
class NavigationProperty(_BatchConstructor):
    """
    A navigation property allows navigation to related entities.

    (CSDL: #sec_NavigationProperty)
    """

    name: SimpleIdentifier
    type: builtins.type[EntityType] | Collection
    contents: list[Annotation] = field(default_factory=list)
    nullable: bool = field(default=True, kw_only=True)
    partner: str | None = field(default=None, kw_only=True)
    contains_target: bool = field(default=False, kw_only=True)


@dataclass(slots=True)
class NavigationPropertyBinding(_BatchConstructor):
    """
    Describes which entity set contains related entities to an entity type/set.

    (CSDL: #sec_NavigationPropertyBinding)
    """

    path: str
    target: str


@dataclass(slots=True)
class PropertyRef(_BatchConstructor):
    """Case-sensitive key property path and its optional URL key-predicate alias."""

    name: str
    alias: str | None = None


@dataclass(slots=True, init=False)
class Key(_BatchConstructor):
    """Ordered property references defining entity identity within an entity set."""

    refs: tuple[PropertyRef, ...]

    def __init__(self, name: str | Iterable[PropertyRef], alias: str | None = None) -> None:
        if isinstance(name, str):
            self.refs = (PropertyRef(name, alias),)
        else:
            if alias is not None:
                raise ValueError("Each property reference supplies its own alias")
            self.refs = tuple(name)
        if not self.refs or len({ref.name for ref in self.refs}) != len(self.refs):
            raise ValueError("A primary key requires distinct property references")

    @classmethod
    def from_element(cls, element: Element) -> Self:
        """Read the key's property paths and optional aliases in declaration order."""
        return cls(
            PropertyRef(ref.attrib["Name"], ref.get("Alias"))
            for ref in edm_children(element, "PropertyRef")
        )

    def path_aliases(self, reserved_names: Iterable[str]) -> dict[str, str]:
        """Map nested key paths to URL aliases and check for name collisions."""
        reserved = set(reserved_names)
        aliases: dict[str, str] = {}
        for ref in self.refs:
            if "/" in ref.name:
                if not ref.alias or ref.alias in reserved:
                    raise ValueError(f"Key path {ref.name} requires a unique alias")
                aliases[ref.name] = SimpleIdentifier(ref.alias)
                reserved.add(ref.alias)
            elif ref.alias is not None:
                raise ValueError(f"Direct key property {ref.name} cannot have an alias")
        return aliases

    @property
    def name(self) -> str:
        """Path of a single-property key."""
        (ref,) = self.refs
        return ref.name

    @property
    def alias(self) -> str | None:
        """URL alias of a single-property key."""
        (ref,) = self.refs
        return ref.alias


@dataclass(slots=True)
class EntityType(_BatchConstructor):
    """
    An entity type is the template for an entity.

    Each entity instance has a canonical key/url (OData v4.01 Part 2: 4.3.3).
    https://docs.oasis-open.org/odata/odata/v4.01/odata-v4.01-part1-protocol.html#sec_DataModel

    (CSDL: #sec_EntityType)
    """

    name: SimpleIdentifier
    contents: list[Key | Property | NavigationProperty | Annotation] = field(default_factory=list)
    base_type: EntityType | None = field(default=None, kw_only=True)
    abstract: bool = field(default=False, kw_only=True)
    open_type: bool = field(default=False, kw_only=True)
    has_stream: bool = field(default=False, kw_only=True)

    @property
    def keys(self) -> list[Key]:
        """Return key declarations on this entity type in document order."""
        return _children_of(self.contents, Key)

    @property
    def properties(self) -> list[Property]:
        """Return structural properties declared directly on this entity type, in order."""
        return _children_of(self.contents, Property)

    @property
    def navigation_properties(self) -> list[NavigationProperty]:
        """Return navigations declared directly on this entity type, in order."""
        return _children_of(self.contents, NavigationProperty)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)

    def __post_init__(self) -> None:
        if self.base_type is not None:
            self.contents = [*self.contents, *self.base_type.contents]

    @property
    def key(self) -> Key | None:
        """Combine key declarations into a single ordered key, including inherited members."""
        keys = self.keys
        if len(keys) > 1:
            return Key(ref for key in keys for ref in key.refs)
        return keys[0] if keys else None


type EntityTypeReference = str | type[EntityType]


@dataclass(slots=True)
class EntitySet(_BatchConstructor):
    """
    Entity sets are top-level collection-valued resources.

    (CSDL: #sec_EntitySet)
    """

    name: str
    entity_type: EntityTypeReference
    contents: list[NavigationPropertyBinding | Annotation] = field(default_factory=list)

    @property
    def navigation_property_bindings(self) -> list[NavigationPropertyBinding]:
        """Return the navigation bindings declared on this source in document order."""
        return _children_of(self.contents, NavigationPropertyBinding)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)


@dataclass(slots=True)
class Singleton(_AttributeConstructor):
    """A container resource exposing a single entity (CSDL 13.3)."""

    name: str
    type: EntityTypeReference
    contents: list[NavigationPropertyBinding | Annotation] = field(default_factory=list)
    nullable: bool = field(default=False, kw_only=True)

    @property
    def navigation_property_bindings(self) -> list[NavigationPropertyBinding]:
        """Return the navigation bindings declared on this source in document order."""
        return _children_of(self.contents, NavigationPropertyBinding)

    @property
    def annotations(self) -> list[Annotation]:
        """Return annotations attached directly to this declaration, in document order."""
        return _children_of(self.contents, Annotation)

    @property
    def entity_type(self) -> EntityTypeReference:
        """Return the entity type named by the singleton's Type attribute."""
        return self.type


@dataclass(slots=True)
class EntityContainer(_AttributeConstructor):
    """Entity-bearing resources declared directly in a CSDL container."""

    name: str
    resources: dict[str, EntitySet | Singleton] = field(default_factory=dict)
    extends: str | None = None

    @classmethod
    def from_element(cls, element: Element, *, version: str | None = None) -> Self:
        """Read entity sets, singletons, and their navigation bindings in document order."""
        container = cls(element.attrib["Name"], extends=element.get("Extends"))
        namespace = element.tag.rpartition("}")[0] + "}"
        for child in element:
            resource: EntitySet | Singleton
            if child.tag == namespace + "EntitySet":
                resource = EntitySet(child.attrib["Name"], child.attrib["EntityType"])
            elif child.tag == namespace + "Singleton":
                nullable = child.get("Nullable", "false")
                if version == "4.0" and "Nullable" in child.attrib:
                    raise ValueError(
                        f"{container.name}/{child.attrib['Name']}: singleton Nullable requires OData 4.01"
                    )
                if nullable not in ("true", "false"):
                    raise ValueError(
                        f"{container.name}/{child.attrib['Name']}: invalid singleton Nullable {nullable!r}"
                    )
                resource = Singleton(
                    child.attrib["Name"], child.attrib["Type"], nullable=nullable == "true"
                )
            else:
                continue
            if resource.name in container.resources:
                raise ValueError(f"Duplicate resource: {container.name}/{resource.name}")
            for binding in child.findall(namespace + "NavigationPropertyBinding"):
                resource.contents.append(
                    NavigationPropertyBinding(binding.attrib["Path"], binding.attrib["Target"])
                )
            container.resources[resource.name] = resource
        return container
