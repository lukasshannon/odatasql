"""Machine-readable descriptions of the existing STRICT SQLite codecs."""

from xml.etree.ElementTree import Element

from odatasql import edm
from odatasql.schema.expressions import has_constant_annotation


def describe_storage(
    primitive: type[edm.PrimitiveType],
    facets: dict[str, str],
    key_codec: str | None,
    *,
    modern: bool,
    enumeration: bool,
    annotations: list[Element],
) -> dict:
    """Describe the resolved primitive, including normalization specific to keys."""
    codec = f"odatasql.edm.{primitive.__name__}"
    result: dict = {
        "dialect": "sqlite",
        "declared_type": primitive.sql_type,
        "primitive": primitive.edm_name,
        "encode": key_codec or f"{codec}.to_sql",
        "decode": f"{codec}.from_sql",
        "canonical_key": bool(key_codec),
    }
    if issubclass(primitive, edm.Integer):
        result.update(
            format="enum-integer" if enumeration else "integer",
            minimum=str(primitive.minimum),
            maximum=str(primitive.maximum),
        )
    elif primitive is edm.Boolean:
        result.update(format="boolean", false=0, true=1)
    elif primitive is edm.Decimal:
        result.update(
            format="decimal-string",
            radix=10,
            ordering="lexical",
            scale_preserved=not key_codec,
            special_values=(
                ["NaN", "INF", "-INF"]
                if facets.get("Scale", "").strip().lower() == "floating"
                else []
            ),
        )
    elif issubclass(primitive, edm.Floating):
        result.update(
            format="ieee754",
            bits=32 if primitive is edm.Single else 64,
            special_text=["NaN", "INF", "-INF", "-0"],
        )
    elif primitive is edm.String:
        result.update(
            format="text",
            unicode=facets.get("Unicode") not in ("false", "0"),
            normalization="none",
            padding="preserve",
        )
    elif issubclass(primitive, edm.Binary):
        result.update(
            format="bytes",
            transport=(
                "stream" if primitive is edm.Stream else ("base64url" if modern else "base64")
            ),
        )
    elif primitive is edm.Guid:
        result.update(format="uuid", case="lower", hyphenated=True)
    elif primitive in (edm.Time, edm.Duration):
        result.update(format="day-time-duration", units="seconds" if key_codec else "as-supplied")
    elif issubclass(primitive, edm.Temporal):
        result.update(format="iso8601")
        if issubclass(primitive, edm.DateTime):
            result.update(separator="T", offset="none")
        if primitive is edm.DateTimeOffset:
            result.update(offset="utc" if key_codec else "preserve")
    elif issubclass(primitive, edm.SpatialText):
        result.update(format="ewkt", srid=primitive.srid_facet(facets))
    else:
        raise ValueError(f"No storage description for {primitive.edm_name}")
    if issubclass(primitive, (edm.Binary, edm.String)):
        result["fixed_length"] = facets.get("FixedLength") in (
            "true",
            "1",
        ) or has_constant_annotation(annotations, "Semantics.FixedLength", "Bool", "true")
    for name in ("Precision", "Scale", "MaxLength", "FixedLength"):
        if name in facets:
            result.setdefault("effective_facets", {})[name] = facets[name]
    return result
