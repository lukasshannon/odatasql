# Source metadata and SQLite storage

Compile a local example without contacting a service.

```sh
odatasql compile examples/catalog-v4/metadata.edmx --out build/recipe
```

Open **Source** in `schema.html` or `schema.md`. The inventory lists the entry document, resolved references, protocol versions, schema namespaces and aliases, containers, namespace scopes and annotation counts. Expand **Source annotations** on a mapped type or property in HTML for the corresponding XML details. A declaration can survive here even if no SQLite column implements it. Use the separate coverage report to check enforcement.

## Reading the source index

`mapping.json` contains `source.version` (currently `1.0`), `source.documents` and `source.targets`. All indexes are zero-based within this recipe. This example reads the catalog type annotation and its decimal storage contract.

```python
import json
from pathlib import Path

recipe = json.loads(Path("build/recipe/mapping.json").read_bytes())
source = recipe["source"]
for ref in source["targets"]["Example.Item"]:
    doc = source["documents"][ref["document"]]
    node = doc["nodes"][ref["node"]]
    for index in node.get("annotations", {}).get("elements", []):
        print(doc["nodes"][index]["attributes"]["Term"])

amount = recipe["entities"]["Example.Item"]["properties"]["Amount"]
print(amount["type"], amount["storage"]["declared_type"], amount["storage"]["format"])
```

The example prints `Core.Description` and `Edm.Decimal TEXT decimal-string`.

- Document 0 is the entry EDMX. Resolved references follow in URI order. Each document records its SHA-256, EDMX namespace and version, protocol fields, schemas and containers. For v4 the protocol summary uses the EDMX version. The EDM namespace and any explicit schema version are recorded separately. Missing versions are left unspecified.
- A namespace declaration has a `prefix` (empty for the default), `uri` and `scope` pointing to its declaring node. A child inherits that binding until it redeclares the prefix. Siblings outside that scope keep their previous bindings.
- `nodes` records the original element order. Each entry has an expanded `name`, string `attributes` and ordered `children` indexes. Read `text` first, then each child followed by its `tail` to recover mixed content. Namespaced names use `{uri}local`. Unqualified attributes retain their local names.
- On an annotated declaration, `annotations.attributes` lists extension attribute names in the node's attribute map. `annotations.elements` points to entire expression trees. Counts cover the outer annotations and extension attributes on declarations. Nested expressions remain part of their parent. Repeated elements, qualifiers and unknown attributes are retained.
- `targets` maps a declaration path to a **list** of document and node references. Inspect each node's name and attributes to distinguish declarations, overloads and external annotation groups. A group's original `Target` is retained alongside its alias-expanded path. This inventory includes supplied declarations regardless of which rules the compiler applies. Imported terms still follow their existing include filters.

**Keep the original capture or local XML files with the recipe.** These are the lexical source artifacts. Match their exact bytes to `documents[].sha256` and `input_sha256`. The mapping holds XML-decoded strings. Character references, CDATA boundaries, original quoting, encoding and comments require the original files. No extra raw XML copy is placed in the recipe.

Treat recipes as sensitive. Extensions can disclose implementation details and internal identifiers. Compilation refuses recognizable credential fields, bearer credentials and credential-bearing URLs before publishing. This guard cannot identify arbitrary secrets in free text. Review the input and restrict access to the output.

## Reading storage descriptions

`storage_version` is `1.0`. Scalar property mappings and collection `item_properties` include `storage` alongside `notes`. The existing `type` and `facets` describe the compiler's interpreted property. The source nodes retain the declarations before normalization. No source database engine or physical store type is inferred in this format.

`storage.primitive` resolves type definitions and enum representations. `declared_type` is the SQLite STRICT column type. `encode` and `decode` identify the Python primitive methods for decoded EDM values. Treat those names as documentation and use a trusted registry when selecting codecs. Handle SQL NULL separately. Check `effective_facets` for applicable precision, scale and length settings.

| Format | SQLite representation and limits |
|---|---|
| `integer`, `enum-integer` | INTEGER. Range bounds are decimal strings so JavaScript can read Int64 limits exactly. Consult the enumeration for allowed members. |
| `boolean` | INTEGER with explicit false and true codes. |
| `decimal-string` | Fixed-point TEXT. Ordering is lexical unless a decimal collation is registered. Canonical keys remove redundant zeros. Special tokens apply only to floating scale. |
| `ieee754` | STRICT ANY with numeric finite values and text tokens for exceptions and negative zero. Check `bits` before converting. |
| `iso8601` | Date, clock or timestamp TEXT. Local timestamps have no offset. Offset timestamp keys normalize to UTC. |
| `day-time-duration` | Duration or legacy time TEXT. Canonical keys use elapsed seconds. |
| `text` | TEXT. Check Unicode and fixed-length flags. Padding is preserved. |
| `uuid` | Lowercase hyphenated TEXT. |
| `bytes` | BLOB. Decode the indicated wire representation first. |
| `ewkt` | Extended well-known text with SRID. Spatial operations require separate support. |
| `coordinate-columns` | Point entries in `structured_properties` identify the coordinate codec and SRID. Use the mapped member columns. |

`canonical_key` identifies a key or reference using a special equality codec. These codecs can preserve equality while changing spelling, scale or offset. See [SQLite storage](storage.md) for the comparison functions and constraints.

Earlier recipes may lack both versioned blocks. Recompile the same inputs to add them. Existing commands, SQL, property notes and database layouts remain unchanged. Consumers comparing equivalent models should compare the interpreted mapping separately from `source` and `input_sha256`, which can differ for equivalent XML.
