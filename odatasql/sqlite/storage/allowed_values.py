"""Translate constant Validation.AllowedValues records into SQLite membership checks."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, NotRequired, TypedDict
from xml.etree.ElementTree import Element

from odatasql.edm import (
    Binary,
    Boolean,
    Date,
    DateTimeOffset,
    Decimal,
    Duration,
    Floating,
    Guid,
    Int64,
    Integer,
    PrimitiveType,
    String,
    TimeOfDay,
)
from odatasql.schema.expressions import (
    ApplicationExpression,
    expression,
    expression_children,
    literal_text,
)
from odatasql.schema.namespaces import expand_alias, expand_type_alias
from odatasql.sqlite import SQLiteValue
from odatasql.sqlite.sources.references import EDM
from odatasql.sqlite.storage.columns import Column, literal, property_type, q
from odatasql.sqlite.storage.duration_domain import duration_checks

if TYPE_CHECKING:
    from odatasql.sqlite.compiler import Table
    from odatasql.sqlite.model import Model


TERM = "Org.OData.Validation.V1.AllowedValues"


class ValueLiteral(TypedDict):
    """CSDL value spelling and constant descriptions preserved in the offline report."""

    kind: str
    text: str
    description: NotRequired[str]
    qualified_descriptions: NotRequired[dict[str, str]]


def described_literal(
    record: Element, kind: str, text: str, aliases: Mapping[str, str]
) -> ValueLiteral:
    """Keep each constant Core.Description under its own qualifier."""
    result: ValueLiteral = {"kind": kind, "text": text}
    qualifiers: set[str | None] = set()
    for annotation in record.findall(EDM + "Annotation"):
        if expand_alias(annotation.attrib["Term"], aliases) != "Org.OData.Core.V1.Description":
            continue
        qualifier = annotation.get("Qualifier")
        if qualifier in qualifiers:
            raise ValueError(
                f"duplicate Core.Description with qualifier {qualifier!r} on {kind} {text!r}"
            )
        qualifiers.add(qualifier)
        expression_kind, value = expression(annotation, {"Term", "Qualifier"})
        if expression_kind != "String":
            continue
        if isinstance(value, Element) and not expression_children(value):
            value = literal_text(value)
        if isinstance(value, str):
            if qualifier is None:
                result["description"] = value
            else:
                result.setdefault("qualified_descriptions", {})[qualifier] = value
    return result


def records(annotation: Element, aliases: Mapping[str, str]) -> Iterator[ValueLiteral]:
    """Read typed literals and any constant descriptions from an AllowedValues collection."""
    kind, collection = expression(annotation, {"Term", "Qualifier"})
    if kind is None:
        return
    if kind != "Collection" or not isinstance(collection, Element):
        raise ApplicationExpression("collection expression requires evaluation")
    for record in expression_children(collection):
        if record.tag != EDM + "Record":
            raise ApplicationExpression("collection member requires evaluation")
        if (
            "Type" in record.attrib
            and expand_alias(record.attrib["Type"], aliases)
            != "Org.OData.Validation.V1.AllowedValue"
        ):
            raise ApplicationExpression("record uses another structured type")
        members = expression_children(record)
        if not members:
            yield described_literal(record, "Null", "", aliases)
            continue
        if (
            len(members) != 1
            or members[0].tag != EDM + "PropertyValue"
            or members[0].get("Property") != "Value"
        ):
            raise ValueError("expected one AllowedValue.Value property")
        kind, value = expression(members[0], {"Property"})
        if kind is None or value is None:
            raise ValueError("missing AllowedValue.Value expression")
        if kind == "Null" and (isinstance(value, str) or literal_text(value).strip()):
            raise ValueError("Null requires an empty element expression")
        if not isinstance(value, str):
            if expression_children(value):
                raise ApplicationExpression("nested expression requires evaluation")
            value = literal_text(value)
        yield described_literal(record, kind, value, aliases)


def encode(
    primitive: type[PrimitiveType], kind: str, text: str, version: str | None
) -> SQLiteValue | tuple[int, str]:
    """Convert a CSDL constant into the comparison value used for its primitive type."""
    if kind == "Null":
        return None
    if kind == "String" and primitive is String:
        return text
    if kind == "Int" and issubclass(primitive, Integer):
        return primitive.to_sql(Int64.from_literal(text))
    if kind == "Bool" and primitive is Boolean:
        text = text.strip(" \t\r\n")
        if text not in ("true", "false"):
            raise ValueError("expected true or false in Bool expression")
        return int(text == "true")
    if kind == "Guid" and primitive is Guid:
        return Guid.to_sql(Guid.from_literal(text))
    if kind == "Binary" and primitive is Binary:
        return Binary.from_base64url(text)
    if kind == "Decimal" and primitive is Decimal:
        number = Decimal.from_literal(text, version=version)
        if not number.is_finite():
            return Decimal.to_sql(number)
        if not number:
            return "0"
        # Keep scientific constants compact even when the exponent is large.
        sign, digits, _ = number.as_tuple()
        significant = "".join(map(str, digits)).rstrip("0")
        return f"{'-' if sign else ''}{significant}:{number.adjusted()}"
    if kind == "Float" and issubclass(primitive, Floating):
        value = primitive.to_sql(primitive.from_literal(text, version=version))
        return 0 if value == "-0" else value
    if primitive is Duration and kind == "Duration":
        return format(Duration.from_csdl_constant(text), "f")
    if primitive is DateTimeOffset and kind == "DateTimeOffset":
        # A CSDL constant also conforms to xs:dateTimeStamp, which requires
        # seconds and uppercase delimiters. Stored OData values allow HH:MM.
        text = text.strip(" \t\r\n")
        if "T" not in text or text.endswith("z") or text.partition("T")[2][5:6] != ":":
            raise ValueError("expected a CSDL dateTimeStamp with seconds and a timezone")
        return DateTimeOffset.instant(text)
    if primitive in (Date, TimeOfDay) and kind == primitive.__name__:
        return primitive.to_sql_key(text)
    raise ApplicationExpression(f"{kind} expression on {primitive.edm_name} requires evaluation")


def timestamp_keys(instant: tuple[int, str]) -> Iterator[str]:
    """Describe an instant relative to each local date reachable at a valid offset."""
    year, stamp = instant
    month_day, clock = stamp.split("T")
    month, day = map(int, month_day.split("-"))
    # A Gregorian cycle preserves leap days and works outside datetime's year range.
    day_in_cycle = date(2000 + year % 400, month, day)
    utc_minute = int(clock[:2]) * 60 + int(clock[3:5])
    seconds = clock[6:].replace(".", "")
    for days in (-1, 0, 1):
        minute = utc_minute - days * 1440
        if -840 <= minute < 1440 + 840:
            local = day_in_cycle + timedelta(days=days)
            local_year = DateTimeOffset.year_text(year + local.year - day_in_cycle.year)
            yield f"{local_year}-{local.month:02}-{local.day:02}/{minute}/{seconds}"


def timestamp_comparison(c: str) -> str:
    """Build a SQLite expression for comparing timestamps across offsets and precisions."""
    # Keep the local date as text. Only the minute and timezone offset need
    # arithmetic, so extended years and fractional seconds retain every digit.
    t = f"instr(upper({c}),'T')"
    day = f"substr({c},1,{t}-1)"
    day = f"(CASE WHEN {c} GLOB '-0000-*' THEN substr({day},2) ELSE {day} END)"
    zulu = f"upper(substr({c},-1))='Z'"
    sign = f"CASE substr({c},-6,1) WHEN '-' THEN -1 ELSE 1 END"
    offset = f"(CASE WHEN {zulu} THEN 0 ELSE ({sign})*(substr({c},-5,2)*60+substr({c},-2)) END)"
    minute = f"(substr({c},{t}+1,2)*60+substr({c},{t}+4,2)-{offset})"
    clock = f"substr({c},{t}+1,length({c})-{t}-(CASE WHEN {zulu} THEN 1 ELSE 6 END))"
    seconds = f"coalesce(nullif(substr({clock},7,2),''),'00') || rtrim(substr({clock},10),'0')"
    return f"({day} || '/' || {minute} || '/' || {seconds})"


def comparison_value(primitive: type[PrimitiveType], c: str) -> str:
    """Build the SQLite expression that compares stored values with allowed constants."""
    if primitive is Decimal:
        # Normalize only text. SQLite numeric casts round large decimals.
        unsigned = f"ltrim({c},'-')"
        digits = f"ltrim(replace({unsigned},'.',''),'0')"
        fraction = f"substr({unsigned},instr({unsigned}||'.','.')+1)"
        exponent = f"(length({digits})-length({fraction})-1)"
        return (
            f"(CASE WHEN {c} IN ('INF','-INF','NaN') THEN {c} WHEN {digits}='' THEN '0' "
            f"ELSE (CASE WHEN substr({c},1,1)='-' THEN '-' ELSE '' END) || "
            f"rtrim({digits},'0') || ':' || {exponent} END)"
        )
    if issubclass(primitive, Floating):
        return f"(CASE {c} WHEN '-0' THEN 0 WHEN 1e999 THEN 'INF' WHEN -1e999 THEN '-INF' ELSE {c} END)"
    if primitive is DateTimeOffset:
        return timestamp_comparison(c)
    if primitive is Date:
        return f"(CASE WHEN {c} GLOB '-0000-*' THEN substr({c},2) ELSE {c} END)"
    if primitive is TimeOfDay:
        return (
            f"(CASE WHEN length({c})=5 THEN {c}||':00' WHEN instr({c},'.') "
            f"THEN rtrim(rtrim({c},'0'),'.') ELSE {c} END)"
        )
    return c


@dataclass(frozen=True)
class AllowedValues:
    """Constant values accepted by a property and the codec used to compare them."""

    target: str
    primitive: type[PrimitiveType]
    values: tuple
    literals: tuple[ValueLiteral, ...]

    def check(self, column: str) -> str:
        """Build a membership predicate that also checks whether the set permits SQL NULL."""
        present = (value for value in self.values if value is not None)
        if self.primitive is DateTimeOffset:
            values = [literal(key) for instant in present for key in timestamp_keys(instant)]
        else:
            values = [literal(value) for value in present]
        matches = (
            f"{comparison_value(self.primitive, column)} IN ({', '.join(values)})"
            if values
            else "0"
        )
        return f"(CASE WHEN {column} IS NULL THEN {int(None in self.values)} ELSE {matches} END)"


def column_checks(
    table: str, descriptor: Column, rules: Sequence[AllowedValues], triggers: list[str]
) -> list[str]:
    """Return column checks and append any triggers needed for duration comparisons."""
    if rules and rules[0].primitive is Duration:
        return duration_checks(table, descriptor, rules, triggers)
    return [rule.check(q(descriptor.name)) for rule in rules]


def scoped_property(model: Model, containers: dict, target: str) -> Element | None:
    """Locate the declaration an instance-specific annotation can override."""
    owner, *segments = target.split("/")
    if not segments:
        return None
    if owner in containers:
        resource = containers[owner]["resources"].get(segments[0])
        if resource is None:
            return None
        owner = resource["entity_type"]
        segments = segments[1:]
    member = None
    for segment in segments:
        if "." in segment:
            owner = segment
            member = None
            continue
        node = model.elements.get(owner)
        if node is None or node.tag not in (EDM + "EntityType", EDM + "ComplexType"):
            return None
        member = next(
            (
                p
                for base in model.lineage(owner, node.tag[len(EDM) :])
                for p in model.elements[base]
                if p.tag in (EDM + "Property", EDM + "NavigationProperty")
                and p.get("Name") == segment
            ),
            None,
        )
        if member is None:
            return None
        typ = member.attrib["Type"]
        owner = model.resolve(typ[11:-1] if typ.startswith("Collection(") else typ)
    return member


def operation_members(schema: Element, aliases: Mapping[str, str]) -> Iterator[tuple[str, Element]]:
    """Identify parameters and results by the CSDL target of their operation overload."""
    for operation in schema:
        if operation.tag not in (EDM + "Function", EDM + "Action"):
            continue
        parameters = operation.findall(EDM + "Parameter")
        signature = parameters
        if operation.tag == EDM + "Action":
            signature = parameters[:1] if operation.get("IsBound") in ("true", "1") else []
        types = [expand_type_alias(parameter.attrib["Type"], aliases) for parameter in signature]
        owner = f'{schema.attrib["Namespace"]}.{operation.attrib["Name"]}({",".join(types)})'
        for parameter in parameters:
            yield f'{owner}/{parameter.attrib["Name"]}', parameter
        result = operation.find(EDM + "ReturnType")
        if result is not None:
            yield f"{owner}/$ReturnType", result


def declarations(
    model: Model, schema_versions: Mapping[Element, str | None]
) -> tuple[dict[Element, AllowedValues], list[dict]]:
    """Collect constant value domains and record annotations that need application evaluation."""
    targets = {}
    for schema, version in schema_versions.items():
        for node in schema:
            if node.tag not in (EDM + "TypeDefinition", EDM + "EntityType", EDM + "ComplexType"):
                continue
            owner = schema.attrib["Namespace"] + "." + node.attrib["Name"]
            if node.tag == EDM + "TypeDefinition":
                targets[owner] = node, version
            for prop in node.findall(EDM + "Property"):
                targets[owner + "/" + prop.attrib["Name"]] = prop, version

    domains, application, seen = {}, [], set()

    def record(
        target: str,
        qualifier: str | None,
        annotation: Element,
        version: str | None,
        aliases: Mapping[str, str],
    ) -> None:
        if (target, qualifier) in seen:
            raise ValueError(f"{target}: duplicate AllowedValues with qualifier {qualifier!r}")
        seen.add((target, qualifier))
        try:
            if qualifier is not None:
                raise ApplicationExpression("qualifier requires application selection")
            if target not in targets:
                raise ApplicationExpression("target requires context-specific evaluation")
            node, _ = targets[target]
            primitive: type[PrimitiveType] | None
            if node.tag == EDM + "TypeDefinition":
                primitive = model.type_definitions[target].underlying_type
            else:
                if node.attrib["Type"].startswith("Collection("):
                    raise ApplicationExpression("annotation targets a collection")
                primitive, enum, _ = property_type(model, node)
                if primitive is None or enum is not None:
                    raise ApplicationExpression("target requires structured value comparison")
            if primitive not in (
                String,
                Guid,
                Boolean,
                Binary,
                Date,
                DateTimeOffset,
                Decimal,
                Duration,
                TimeOfDay,
            ) and not issubclass(primitive, (Integer, Floating)):
                raise ApplicationExpression("target requires a different value comparison")
            literals = tuple(records(annotation, aliases))
            values = (encode(primitive, item["kind"], item["text"], version) for item in literals)
            domains[node] = AllowedValues(target, primitive, tuple(dict.fromkeys(values)), literals)
        except ApplicationExpression as exc:
            application.append({"target": target, "qualifier": qualifier, "reason": str(exc)})
        except (TypeError, ValueError, ArithmeticError) as exc:
            raise ValueError(f"{target}: invalid AllowedValues: {exc}") from exc

    for target, (element, version) in targets.items():
        for annotation in element.findall(EDM + "Annotation"):
            if expand_alias(annotation.attrib["Term"], model.aliases) == TERM:
                record(target, annotation.get("Qualifier"), annotation, version, model.aliases)
    operation_types = {}
    for schema, version in schema_versions.items():
        for target, member in operation_members(schema, model.aliases):
            declared = expand_type_alias(member.attrib["Type"], model.aliases)
            operation_types[target] = declared
            if member.tag != EDM + "Parameter":
                continue
            for annotation in member.findall(EDM + "Annotation"):
                if expand_alias(annotation.attrib["Term"], model.aliases) == TERM:
                    record(target, annotation.get("Qualifier"), annotation, version, model.aliases)
    for item in (*model.annotations, *model.imported_annotations):
        if item.term == TERM:
            record(item.target, item.qualifier, item.element, item.version, item.aliases)
    # A type domain applies independently of an annotation on the parameter itself.
    for target, declared in operation_types.items():
        collection = declared.startswith("Collection(")
        name = declared[11:-1] if collection else declared
        if name in model.type_definitions and targets[name][0] in domains:
            subject = (
                "the return value" if target.endswith("/$ReturnType") else "the parameter value"
            )
            if collection:
                subject = "each collection item"
            application.append(
                {
                    "target": target,
                    "type_definition": name,
                    "qualifier": None,
                    "reason": f"validate {subject} against the allowed values of {name}",
                }
            )
    return domains, application


def mapping(model: Model, containers: dict, tables: Iterable[Table]) -> dict:
    """Remove overridden table-wide rules and report where each remaining rule is enforced."""
    applied: list[dict] = []
    application = list(model.application_allowed_values)
    overridden = set()
    for item in model.application_allowed_values:
        if item["qualifier"] is None:
            member = scoped_property(model, containers, item["target"])
            if member is not None and (rule := model.allowed_values.get(member)):
                overridden.add(rule.target)
                application.append(
                    {
                        "target": rule.target,
                        "qualifier": None,
                        "reason": f"overridden at {item['target']}",
                    }
                )
    # A more specific target may permit values excluded by the declaration.
    # Remove table-wide constraints that would reject valid rows in that scope.
    for table in tables:
        for path, rules in table.allowed_values.items():
            rules[:] = [rule for rule in rules if rule.target not in overridden]
            applied.extend(
                {"target": rule.target, "table": table.name, "column": table.column_names[path]}
                for rule in rules
            )
    result: dict = {}
    if model.allowed_values:
        result["allowed_value_domains"] = {
            rule.target: {
                "primitive_type": rule.primitive.edm_name,
                "literals": list(rule.literals),
            }
            for rule in model.allowed_values.values()
        }
    if applied:
        result["allowed_values"] = applied
    declared = {rule.target for rule in model.allowed_values.values()}
    unmapped = declared - overridden - {entry["target"] for entry in applied}
    if unmapped:
        result["unmapped_allowed_values"] = sorted(unmapped)
    if application:
        result["application_allowed_values"] = application
    return result
