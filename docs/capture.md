# Capture metadata

Installing odatasql also installs Requests for the capture command. Supply the service root or its `$metadata` URL. Omit `--prompt-token` for anonymous access.

```sh
python -m odatasql.capture --service-url 'https://example.org/catalog/' --mode check --prompt-token --out captures/catalog
python -m odatasql.sqlite captures/catalog --out build/catalog
```

For supplementary request headers, use repeatable `--header NAME:VALUE` for public values and `--prompt-header NAME` or `--header-stdin` for secrets. Capture ignores Requests environment settings by default. Use `--trust-env` to opt into proxy, CA bundle and netrc configuration. Use `odatasql fetch` to capture and populate with the same credentials. [Population and request examples](populate.md)

Check mode (`--mode check`) reads the service document and XML metadata. Full mode (the default) also follows metadata references and tests declared collection and navigation routes with empty queries. Captures include the original XML, a structured inventory, and a request manifest.

Both modes record the service document's resource listing under `advertised_resources` in `summary.json`. JSON listings retain the supplied names, kinds and URLs. For entries with a URL, `resolved_url` gives its address after applying the nearest OData context URL or the service document URL. AtomPub listings retain the original collection link in `url` and its absolute address in `resolved_url`. Relative links use the service document URL and any enclosing `xml:base` declarations. An empty list means the response page lists no resources. A null value means the successful response could not be interpreted. For a named listing, each eligible full-mode probe records `listed_in_service_document` alongside its actual HTTP result. When a JSON listing advertises a continuation, the summary records `service_document_has_continuation`. The survey records positive matches on that page and leaves membership unknown for unseen sets. An unlisted set can still be reachable.

For each HTTP attempt, `wait_seconds` in `manifest.json` records the delay the client requested before sending it. Compare this with the preceding attempt’s HTTP status, response headers, or network error to see when retry backoff extended the configured delay.

Use each request's `file` field to locate its saved body. Identical saved content can share a file. If a suggested filename is already occupied, the crawler stores the new content under a separate name. The manifest's `sha256` covers the HTTP response and `saved_sha256` covers the bytes on disk. A body-processing failure retains the HTTP status and response hash, with the exception class in `capture_error`.

In the `schemas` and `references` trees, `kind` gives the XML local name. Each root records its XML namespace, and children inherit it unless they supply a new `namespace`. A value of `""` denotes an unqualified element. Annotation string literals retain their whitespace. For mixed XML content, read the parent's `text`, then each child followed by its `tail`.

In `schema.json`, `entity_sets` and `singletons` list the resources visible through each container, including inherited declarations. Each entry identifies the effective `container_name`, the current `declaration`, and the original resource `origin`. The `type` field preserves the metadata spelling and `entity_type` resolves its namespace alias. Singleton entries include nullability. Both resource kinds list known navigation properties and their declared bindings. If a type or its base is outside the captured document, `unresolved_entity_type` identifies where navigation discovery stopped. [OData singletons and entity containers](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Singleton)

Full mode probes collection routes. A legacy default container can expose an inherited set at the service root. If a base container is outside the captured XML, `unresolved_container_bases` identifies it. Supply its document when compiling the recipe offline. [OData container extensions](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_ExtendinganEntityContainer)

Each EDMX reference needs a `Uri` and at least one `edmx:Include` or `edmx:IncludeAnnotations`. If a linked declaration names a missing type, the compiler reports the expected source URI and qualified name. A dependency's annotation selectors apply to the schemas it contributes. If no applicable selector or schema reference uses a supplied file, the compiler reports its URI as unused. [OASIS CSDL references](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Reference)

For a capture directory, the compiler checks the XML against the metadata response hash in `manifest.json` before publishing the recipe. It uses the recorded request URL to resolve relative schema references, including `xml:base`. The inventory lists the entry document's references in `schema.json` with their resolved URIs and include declarations. Compilation uses saved XML references from a full capture. Supply any missing XML with `--reference URI FILE`. An explicit `--metadata-uri` overrides the base URL and requires explicit reference files if it differs from the captured URL.

After saving valid metadata, the crawler checkpoints `summary.json` before each service, collection and navigation request. The summary records completed HTTP statuses, planned navigation probes and the active route. If the request budget runs out, retries fail or you press Ctrl+C, the partial capture retains that summary. Its `current_request.manifest_offset` is the zero-based index of the first possible attempt in `manifest.json`. A request can have zero recorded attempts.

A finished survey can include HTTP errors. For example, a collection returning 403 has probe state `http_error` and its navigation probes are skipped. A survey that stops early has `survey_status: incomplete`, with later eligible sets still marked `pending`. The compiler can still compile verified XML from an interrupted survey. For a running or incomplete capture, it records that status in `mapping.json` and displays a notice on stderr and in `schema.html`. For a standalone or intentionally edited document, pass the XML file directly.

## Full capture and metadata report

```sh
odatasql capture --service-url https://example.org/catalog/ --mode full --out captures/catalog
odatasql compile captures/catalog --out build/catalog
```

Full capture follows EDMX references recursively, including annotation-only references. It checks the service document's metadata context and explicit metadata entries, follows related service documents and their listing pages, and checks HTTP `Link` targets with `describedby` or `service-desc` relations. The selected adapter can declare extra routes. A repeated URL is checked once and the report retains the links that led to it. [OData service documents](https://docs.oasis-open.org/odata/odata-json-format/v4.01/os/odata-json-format-v4.01-os.html#sec_ServiceDocument) · [IANA link relations](https://www.iana.org/assignments/link-relations/link-relations.xhtml)

Open `metadata-report.json` for each check's URL, discovery sources, state, HTTP status, and zero-based attempt indices into `manifest.json`. A saved EDMX includes its file path and SHA-256 digest. `discovery_status: complete` means all discovered routes were handled, including routes with errors. If the budget runs out or capture is interrupted, the report in the partial capture distinguishes attempted routes from pending ones. Core metadata and adapter enrichment retain their existing failure rules.

Discovered requests share the capture's delay, retry policy, and request budget. Cross-origin checks are anonymous and use a separate HTTP session. Redirects are recorded as failures. Generic capture checks advertised links and the selected adapter's routes. Unadvertised vendor endpoints need an adapter. The survey can follow references in JSON CSDL responses, and the SQLite compiler requires XML CSDL for schema inputs.

## Dataverse Choices

Replace the organization hostname with yours and enter a token for its Web API when prompted.

```sh
odatasql capture --service-url https://YOUR-ORG.crm.dynamics.com/api/data/v9.2/ --adapter dataverse --mode check --prompt-token --out captures/dataverse
odatasql compile captures/dataverse --out build/dataverse
```

The adapter matches table definitions to EDMX entity sets and retrieves local and global choices, multi-select choices, two-option fields, state, and status. It preserves every returned language label and its locale ID. Both capture modes use the same adapter, credential, retry policy, delay, and request budget. Full mode also probes `RelationshipDefinitions` and `GlobalOptionSetDefinitions` and lists the adapter's definition and attribute requests in the metadata report. Large organizations may need a higher `--max-requests`. [Dataverse metadata queries](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/query-metadata-web-api)

The adapter requests the Dataverse global metadata version on each Choice metadata query. If two responses report different versions, the capture stops before replacing the previous snapshot. Rerun the command after the schema changes finish. When the service omits the version, the adapter still checks column names against the table inventory. If it must reread a partially expanded attribute list, each previously observed column must reappear with the same Dataverse type, even if the service returns the columns in a different order. [Dataverse response annotations](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/compose-http-requests-handle-errors)

When Dataverse supplies a count for the expanded `Attributes` collection, capture checks it against the number of distinct attributes after reading all pages. It also verifies any supplied counts for Choice options and their localized labels. The translation count covers the entries in `LocalizedLabels` before the adapter merges `UserLocalizedLabel`. A mismatch stops publication and preserves the previous capture. [OData collection counts](https://docs.oasis-open.org/odata/odata-json-format/v4.01/os/odata-json-format-v4.01-os.html)

Check `choice_inventory` in the capture's `manifest.json` to see which EDMX entity sets matched a Dataverse table definition. Offline compilation copies this inventory into `mapping.json`. Expand **Dataverse Choice coverage** in `schema.html` to see both lists. A matched set can have zero Choice columns. For an unmatched set, Choice coverage is unknown. Captures made before this inventory was added omit the field.

If a captured Choice has no mapped entity column, `choices.unmapped_fields` in `mapping.json` lists it under its entity name. The HTML report marks the field and the SQLite lookup tables retain its codes and translations. If a column exists with an incompatible SQLite type, its entry in `choices.storage` includes `type_mismatch` with the expected and actual SQL types.

Keep the capture directory, including `choices.json` and `manifest.json`, for offline compilation. In `schema.md`, dotted arrows connect mapped Choice columns to their value lookup, and solid arrows show SQLite foreign keys. Open `build/dataverse/schema.html` and expand the choices beside a column. In `schema.sql`, `"@choice/fields"` lists each Choice property and its Dataverse kind, including fields with zero options. Its child table `"@choice/values"` contains one row per entity, property and numeric value. Its child table `"@choice/labels"` contains one row per translation. Unlabeled values still appear in the values table. The entity column keeps its EDMX representation, including the service's representation of multi-select values.

For example, to display an account's single-select category in US English, run this query after loading account rows. The left join keeps rows whose current value has no English label.

```sql
SELECT a.accountid, a.accountcategorycode, l.label
FROM account AS a
LEFT JOIN "@choice/labels" AS l
  ON l.entity = 'Microsoft.Dynamics.CRM.account'
 AND l.property = 'accountcategorycode'
 AND l.value = a.accountcategorycode
 AND l.language = 1033;
```

Try the [offline Dataverse example](../examples/dataverse-choices/README.md) to query localized labels in SQLite and inspect them in the generated HTML.

For a Status Reason option, the `state` column in `"@choice/values"` records its associated state code when supplied. The HTML report displays this code with the option's translations. Run the report's SQL query beside a Status Reason column to see the associated state for each record, even when the requested translation is missing. A missing state is stored as NULL. [Dataverse status option metadata](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/reference/statusoptionmetadata)

When Dataverse returns a named global option set, the HTML report displays its name beside the field. In SQLite, query `"@choice/fields".global_option_set` to find fields using the same definition. The value is NULL for fields without a captured global name, including older captures. [Dataverse option set metadata](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/reference/optionsetmetadatabase)

The `choices.storage` section of `mapping.json` identifies the physical table and column for each mapped Choice field. For a compatible Choice column, the entity's `property_targets` lists its stored column, the lookup value, the language ID, and the label column. Use the entity and property names together when joining these shared lookup tables. For an inherited property the `choices.storage` entry also lists the joins from that table to the selected subtype, including the entity-set key where applicable.

For a mapped Choice column, expand **Query selected labels in SQLite** in the HTML report. The query for an integer column matches each code to the selected language for that entity and property. For a multi-select text column, the query splits the Web API's comma-separated codes with SQLite's built-in JSON functions and joins each code to its localized label. In the SQLite shell, run `.parameter set :language 1036` for French before pasting the query. The query includes the zero-based `selection_index` of each code in the stored text, so repeated and untranslated codes can be located. The query orders results by the entity table’s full primary key and then by selection index. Rows with empty selections are retained with a NULL index. [Dataverse multi-select column format](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/multi-select-picklist)

For a State option, the same lookup table records the service's default status reason code in `default_status`. The HTML report shows it beside the state label and includes it in the SQL query for records with that state. [Dataverse state option metadata](https://learn.microsoft.com/en-us/power-apps/developer/data-platform/webapi/reference/stateoptionmetadata)
