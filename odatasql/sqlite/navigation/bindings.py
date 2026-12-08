"""Resolve CSDL navigation bindings in the model before choosing SQL constraints."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from odatasql.schema.namespaces import edm_children

if TYPE_CHECKING:
    from odatasql.sqlite.model import Model


@dataclass(frozen=True)
class NavigationStep:
    """One navigation and the complex values traversed from its owning entity."""

    navigation: str
    storage_path: str
    complex_types: tuple[tuple[str, str], ...]
    subtype_properties: tuple[tuple[str, str, Element], ...]


@dataclass(frozen=True)
class Endpoint:
    """A binding path with one local step per containment edge and final navigation."""

    entity_type: str
    path: str
    source_types: tuple[str, ...]
    steps: tuple[NavigationStep, ...]


@dataclass(frozen=True)
class ResolvedBinding:
    """One source declaration and its resolved navigation and destination."""

    resource: dict
    source: Endpoint
    destination: dict | None
    target_path: str
    declared_path: str


class BindingPaths:
    """Resolve binding paths through inherited properties, type casts, and containment."""

    def __init__(self, model: Model) -> None:
        self.model = model
        self.members = {
            (typ, child.attrib["Name"]): child
            for typ, element in model.elements.items()
            for tag in ("Property", "NavigationProperty")
            for child in edm_children(element, tag)
        }

    def member(self, typ: str, kind: str, segment: str, context: str) -> tuple[str, Element]:
        """Return the declaring type and member found along the inheritance chain."""
        for owner in reversed(list(self.model.lineage(typ, kind))):
            member = self.members.get((owner, segment))
            if member is not None:
                return owner, member
        raise ValueError(f"{context}: unknown navigation property or path member {typ}.{segment}")

    def subtype_constraint_properties(
        self, declared: str, owner: str, nav: Element, context: str
    ) -> dict[str, tuple[str, Element]]:
        """Find constraint fields that need additional storage on a derived complex value."""
        inherited = set(self.model.lineage(declared, "ComplexType"))
        result = {}
        for ref in edm_children(nav, "ReferentialConstraint"):
            field = ref.get("Property", "").split("/", 1)[0]
            if not field.strip():
                raise ValueError(
                    f"{context}: ReferentialConstraint requires a nonempty Property path"
                )
            base, prop = self.member(owner, "ComplexType", field, context)
            if not prop.tag.endswith("}Property"):
                raise ValueError(
                    f"{context}: referential constraint requires a structural property"
                )
            if base not in inherited:
                result[field] = base, prop
        return result

    def cast(self, typ: str, kind: str, segment: str, context: str) -> str:
        """Resolve a path segment to the same type or a derived type of the required kind."""
        name = self.model.resolve(segment)
        element = self.model.elements.get(name)
        if (
            element is None
            or not element.tag.endswith("}" + kind)
            or typ not in self.model.lineage(name, kind)
        ):
            raise ValueError(f"{context}: invalid type cast from {typ} to {segment}")
        return name

    def implicit_containment(self, start: str, cast: str, context: str) -> tuple[str, ...]:
        """Expand an abbreviated leading cast only through one unambiguous containment path."""
        if cast not in self.model.entities or start in self.model.lineage(cast):
            return ()
        pending: list[tuple[str, tuple[str, ...], frozenset[str]]] = [
            (start, (), frozenset({start}))
        ]
        found: tuple[str, ...] = ()
        while pending:
            current, path, seen = pending.pop()
            if path and current in self.model.lineage(cast):
                if found:
                    raise ValueError(f"{context}: ambiguous containment path to type cast {cast}")
                found = path
                continue
            for owner in self.model.lineage(current):
                for node in edm_children(self.model.entities[owner], "NavigationProperty"):
                    name = node.attrib["Name"]
                    target = self.model.containment_targets.get(f"{owner}.{name}")
                    if target is not None and target not in seen:
                        pending.append((target, (*path, name), seen | {target}))
        return found

    def partner(self, start: str, path: str, context: str) -> tuple[tuple[str, str], Element]:
        """Return the declaration key for an entity cast or the occurrence of an inline member."""
        *prefix, name = path.split("/")
        if all("." in part for part in prefix):
            subtype = start
            for segment in prefix:
                subtype = self.cast(subtype, "EntityType", segment, context)
            owner, member = self.member(subtype, "EntityType", name, context)
            if not member.tag.endswith("}NavigationProperty"):
                raise ValueError(
                    f"{context}: partner path {path} must end in a navigation property"
                )
            if owner != subtype:
                raise ValueError(
                    f"{context}: partner cast below the declaring type requires conditional storage"
                )
            return (owner, name), member
        return (start, path), self.inline_partner(start, path, context)

    def inline_partner(self, start: str, path: str, context: str) -> Element:
        """Find a navigation through complex fields stored on the starting entity row."""
        typ, kind = start, "EntityType"
        segments = path.split("/")
        for index, segment in enumerate(segments[:-1]):
            if "." in segment:
                self.cast(typ, kind, segment, context)
                raise ValueError(
                    f"{context}: partner path {path} requires type-cast-specific storage"
                )
            owner, member = self.member(typ, kind, segment, context)
            if member.tag.endswith("}NavigationProperty"):
                raise ValueError(
                    f"{context}: partner path cannot traverse navigation {owner}.{segment}"
                )
            if index == 0 and owner != start:
                raise ValueError(
                    f"{context}: inherited partner path {path} requires subtype-specific storage"
                )
            raw = member.attrib["Type"]
            typ = self.model.resolve(raw.removeprefix("Collection(").removesuffix(")"))
            declaration = self.model.elements.get(typ)
            if declaration is None or not declaration.tag.endswith("}ComplexType"):
                raise ValueError(
                    f"{context}: partner path cannot traverse scalar {owner}.{segment}"
                )
            if raw.startswith("Collection("):
                raise ValueError(
                    f"{context}: partner path {path} requires collection-item identity"
                )
            kind = "ComplexType"
        _, navigation = self.member(typ, kind, segments[-1], context)
        if not navigation.tag.endswith("}NavigationProperty"):
            raise ValueError(f"{context}: partner path {path} must end in a navigation property")
        return navigation

    def resolve(
        self,
        start: str,
        segments: Sequence[str],
        context: str,
        *,
        containment_target: bool = False,
        version: str | None = None,
    ) -> Endpoint:
        """Walk casts and members, checking CSDL's distinct source and target path rules."""
        typ = start
        kind = "EntityType"
        navigation = None
        canonical = []
        owners = [start]
        steps: list[NavigationStep] = []
        complex_types: dict[str, str] = {}
        storage_segments: list[str] = []
        declared_complex: str | None = None
        subtype_properties: list[tuple[str, str, Element]] = []
        if not containment_target and "." in segments[0]:
            prefix = self.implicit_containment(start, self.model.resolve(segments[0]), context)
            segments = (*prefix, *segments)
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            if "." in segment:
                typ = self.cast(typ, kind, segment, context)
                if last and navigation and (containment_target or version == "4.0"):
                    raise ValueError(f"{context}: trailing type cast is not allowed here")
                canonical.append(typ)
                if kind == "ComplexType":
                    complex_types["/".join(storage_segments)] = typ
                elif navigation is None:
                    owners[-1] = typ
                continue

            owner, member = self.member(typ, kind, segment, context)
            canonical.append(segment)
            if (
                declared_complex is not None
                and kind == "ComplexType"
                and member.tag.endswith("}Property")
                and owner not in self.model.lineage(declared_complex, "ComplexType")
            ):
                subtype_properties.append(("/".join(storage_segments), owner, member))
                storage_segments.append(owner)
            storage_segments.append(segment)
            raw = member.attrib["Type"]
            typ = self.model.resolve(raw.removeprefix("Collection(").removesuffix(")"))
            if containment_target and not last and raw.startswith("Collection("):
                raise ValueError(
                    f"{context}: containment target cannot traverse collection {segment}"
                )
            if member.tag.endswith("}Property"):
                element = self.model.elements.get(typ)
                if last or element is None or not element.tag.endswith("}ComplexType"):
                    raise ValueError(
                        f"{context}: unknown navigation property at structural member {owner}.{segment}"
                    )
                kind = "ComplexType"
                declared_complex = typ
                complex_types["/".join(storage_segments)] = typ
                navigation = None
                continue

            if declared_complex is not None and kind == "ComplexType" and not containment_target:
                if owner not in self.model.lineage(declared_complex, "ComplexType"):
                    additional = self.subtype_constraint_properties(
                        declared_complex, owner, member, context
                    )
                    parent_path = "/".join(storage_segments[:-1])
                    subtype_properties.extend(
                        (parent_path, base, prop) for base, prop in additional.values()
                    )
            kind = "EntityType"
            declared_complex = None
            navigation = f"{owner}.{segment}"
            steps.append(
                NavigationStep(
                    navigation,
                    "/".join(storage_segments),
                    tuple(complex_types.items()),
                    tuple(subtype_properties),
                )
            )
            storage_segments.clear()
            complex_types.clear()
            subtype_properties.clear()
            contains = navigation in self.model.containment_targets
            if containment_target:
                if not contains:
                    raise ValueError(
                        f"{context}: target navigation {navigation} must be containment"
                    )
            elif contains:
                owners.append(typ)
                navigation = None  # The source path must later reach a non-containment navigation.
            elif any("." not in part for part in segments[index + 1 :]):
                raise ValueError(
                    f"{context}: source path cannot traverse non-containment navigation {navigation}"
                )

        if navigation is None:
            required = "containment" if containment_target else "non-containment"
            raise ValueError(f"{context}: binding path must end in a {required} navigation")
        return Endpoint(typ, "/".join(canonical), tuple(owners), tuple(steps))


def binding_target(
    paths: BindingPaths, containers: dict, container_name: str, target: str, context: str
) -> tuple[dict | None, str, str]:
    """Resolve a navigation target to its named resource, entity type, and full path."""
    parts = target.split("/")
    if len(parts) > 1:
        container_name = paths.model.resolve(parts.pop(0))
    if container_name not in containers:
        raise ValueError(f"{context}: unknown navigation target container in {target}")
    resource = containers[container_name]["resources"].get(parts[0])
    if resource is None:
        raise ValueError(f"{context}: unknown navigation target {target}")
    root_path = container_name + "/" + parts[0]
    if len(parts) == 1:
        return resource, resource["entity_type"], root_path
    if resource["kind"] != "Singleton":
        raise ValueError(f"{context}: containment target {target} must start at a singleton")
    endpoint = paths.resolve(
        resource["entity_type"], parts[1:], f"{context} target {target}", containment_target=True
    )
    return None, endpoint.entity_type, root_path + "/" + endpoint.path


def resolve_resource_bindings(
    paths: BindingPaths,
    containers: dict,
    resource: dict,
    resolved: list[ResolvedBinding] | None = None,
) -> dict[str, str]:
    """Record resolved paths and return this declaration's unconditional named-set targets."""
    model = paths.model
    pairs = {}
    declared = resource["declared_navigation_bindings"]
    specialized: set[tuple[str, ...]] = set()
    seen = set()
    container_name = resource["declaration"].partition("/")[0]
    version = model.container_versions[container_name]
    for path, target in declared.items():
        context = f"{resource['declaration']}/{path}"
        source = paths.resolve(resource["entity_type"], path.split("/"), context, version=version)
        if source.path in seen:
            raise ValueError(f"{context}: duplicate navigation binding {source.path}")
        seen.add(source.path)
        destination, actual, target_path = binding_target(
            paths, containers, container_name, target, context
        )
        if actual not in model.lineage(
            source.entity_type
        ) and source.entity_type not in model.lineage(actual):
            raise ValueError(f"{context}: incompatible navigation target {target}")
        if resolved is not None:
            resolved.append(ResolvedBinding(resource, source, destination, target_path, path))
        if "/" in path or destination is None:
            specialized.add(tuple(part for part in source.path.split("/") if "." not in part))
            resource.setdefault("path_bindings", {})[source.path] = {
                "navigation": source.steps[-1].navigation,
                "navigation_type": source.entity_type,
                "target": target_path,
                "target_type": actual,
            }
            continue
        if resource["kind"] == destination["kind"] == "EntitySet":
            pairs[source.steps[-1].navigation] = path, destination["origin"]
    return {nav: origin for nav, (path, origin) in pairs.items() if (path,) not in specialized}


def direct_navigation_pairs(
    model: Model,
    containers: dict,
    navigation_roles: dict[str, tuple[str, str]],
    resolved: list[ResolvedBinding] | None = None,
) -> Iterator[tuple[str, str, str, str]]:
    """Emit only bounds that hold across declarations sharing the same stored origin."""
    paths = BindingPaths(model)
    views: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for container in containers.values():
        for resource in container["resources"].values():
            pairs = resolve_resource_bindings(paths, containers, resource, resolved)
            if resource["kind"] == "EntitySet":
                views.setdefault(resource["origin"], []).append((resource["entity_type"], pairs))

    ancestry = {typ: set(model.lineage(typ)) for typ in model.entities}
    for origin, declarations in views.items():
        navigations = {nav for _, pairs in declarations for nav in pairs}
        for nav in sorted(navigations.intersection(navigation_roles)):
            owner = nav.rpartition(".")[0]
            applicable = [
                pairs
                for typ, pairs in declarations
                if owner in ancestry[typ] or typ in ancestry[owner]
            ]
            # An omitted or specialized binding in any applicable declaration
            # leaves the shared row without an unconditional target restriction.
            if all(nav in pairs for pairs in applicable):
                relation, role = navigation_roles[nav]
                for target in sorted({pairs[nav] for pairs in applicable}):
                    yield relation, role, origin, target
