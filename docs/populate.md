# Populate and compare schemas

Use `odatasql fetch` to capture metadata and populate a database in one invocation. It forwards credentials to both phases after one prompt.

```sh
odatasql fetch --service-url https://example.org/odata/ --out build/catalog.db \
  --capture-out build/capture --prompt-token --prompt-header X-Workspace \
  --header 'OData-Version:4.0' --delay 2 --max-requests 1000 \
  --exclude '^(Credentials|Tokens)$' --on-error skip --repair-references
```

Use `--header NAME:VALUE` for repeatable non-secret headers. Use `--prompt-header NAME` for secret values or `--header-stdin` to read `NAME:VALUE` lines until EOF. If you combine `--token-stdin` and `--header-stdin`, supply the bearer token on the first line. Explicit request headers are excluded from capture evidence and population reports. The metadata phase controls its request-specific `Accept` header so it can read XML metadata.

Run `odatasql populate CAPTURE --out DATABASE` to populate from a complete capture. With a local EDMX, run `odatasql populate --metadata MODEL.edmx --service-url URL --out DATABASE`. Population has no configured pacing delay or global request budget by default. Use `--delay` for a minimum wait before each attempt and `--max-requests` for a budget that includes retries. Fetch uses the same explicit budget across both phases. Population retries HTTP 429 and 503 up to three attempts, with a server-directed wait capped at 60 seconds. HTTP 401 stops the whole run.

Capture, fetch and populate default to ignoring environment proxy, CA bundle and netrc settings. Opt in with `--trust-env` to use the normal Requests environment, including `HTTPS_PROXY` and `REQUESTS_CA_BUNDLE`.

## Paging large entity sets

```sh
odatasql populate build/capture --out build/catalog.db \
  --page-size 250 --page-size-for '^Orders$=50'
```

By default, population follows server-provided continuation links. Set `--page-size N` to request ordered pages with `$top`, `$skip`, and `$orderby` on the complete entity key. A short page ends the read. Repeat `--page-size-for REGEX=N` to override the size for matching sets. The last matching override wins. When a server supplies a next link, the loader follows it verbatim for the remaining pages. A repeated page stops the read if the service appears to ignore `$skip`.

Use `--on-server-error retry-paged` to restart a set read with a page size of 100 when its first unpaged request returns HTTP 500. A failure on a later page follows the normal `--on-error` policy. Both attempts count toward the same request budget. The report's `paging_fallback_sets` lists every set where the fallback was attempted, including those that still failed. The same options apply to `fetch`.

## Probe entity sets

```sh
odatasql populate build/capture --probe --include '^(Orders|Customers)$' \
  --prompt-token --delay 1 --max-requests 10
```

A probe requests `$top=1` from each selected set and prints the HTTP report as JSON. With `--out FILE`, it also saves the report to a new JSON file. Probe mode skips schema compilation, database creation, and server continuation links. The report records HTTP statuses and request counts. HTTP 401 or budget exhaustion stops the probe and reports the checks that remain pending. The normal pacing and retry options apply.

## Per-set query options

Pass `--query-options FILE` to `populate` or `fetch` with a JSON file that uses the exact entity-set names in the metadata.

```json
{
  "Orders": {
    "$filter": "Status eq 'Open'",
    "$select": "*",
    "$orderby": "CreatedAt desc"
  }
}
```

The file can set `$filter`, `$select`, and `$orderby`. Keep every mapped structural property the loader needs in `$select`, or use `*`. The configured options apply to probe requests and to reads of each root set, including reads with an inferred relationship expansion. Server-provided continuation URLs are used as supplied. With offset paging, `$orderby` accepts property paths with optional `asc` or `desc`. The loader appends any missing key properties as tie-breakers. Query values and response bodies stay out of the probe report.

## Partial loads

`--on-error abort` is the default. Use `--on-error skip` to roll back a failing entity set while retaining other sets. This also lets a failed inferred navigation expansion leave missing nullable foreign keys empty while loading the entity set without expansion. Rows that require unavailable inferred values can cause their set to be skipped. `--include REGEX` and `--exclude REGEX` match set names. Repeat either flag to match more patterns. Exclusion wins.

By default, `--on-row-error skip-set` rolls back a set with an invalid row. The `--on-error` policy then determines whether to abort the run or continue with other sets. Use `--on-row-error skip-row` to retain the other valid rows. The loader checks foreign keys after all sets have been read, so a principal can arrive after its dependent. With `skip-row`, the loader removes unresolved dependent rows and checks again for references to rows it removed.

With `--repair-references`, the loader first applies the requested repair to deferred foreign-key violations. It clears a relationship when all of its columns are nullable and outside the primary key. Otherwise it drops the affected rows. The loader repeats the process as needed, then verifies SQLite foreign keys and integrity before publication.

The sibling `DATABASE.report.json` includes `row_errors` with constraint kinds, table and column names where SQLite identifies them, and one-based page and row positions. It includes `skipped_rows_by_constraint` and `skipped_set_summary` with counts by cause and HTTP status. Reports omit row and key values. An aborted load with row errors writes `DATABASE.failed.report.json` separately. Review the report before using a partial snapshot.

### Service errors and timing

Use `--report-service-errors` with `populate`, `populate --probe`, or `fetch` to include the OData code and the first 240 characters of the sanitized first message line. The report associates each error with its source set, phase, and HTTP status. It redacts known bearer tokens, request header values, query values, and common literals such as quoted text and numeric keys. Free-form messages may still contain service data. Leave the option off for reports that will be shared. When a population request aborts the run with this option enabled, the diagnostics go in `DATABASE.failed.report.json`.

An `unresolved_relationships` entry identifies the failed or excluded `source_set` when known, along with the HTTP status when a request failed. If both the expansion and the later set read fail, `set_failure` gives the outcome of the set read.

The `timing` section measures elapsed seconds and breaks out configured pacing, additional retry waits, and HTTP response time. Each attempted set has its own totals, including relationship expansion requests that originated there. The population total includes schema compilation and validation through report preparation. For `fetch`, this measures the population phase.

### Progress display

`populate` and the population phase of `fetch` write progress to stderr. Before reading data, they list the relationship reads and set order and show the minimum request count and configured pacing time. During reads, the status shows the phase, set position, page, elapsed time, estimated time remaining, and requests made. The estimate updates as sets and relationship reads finish. A terminal gets one live status line. Redirect stderr to a file for plain progress lines at phase and set boundaries and at most once every ten seconds for page updates. Failed or skipped work and retry waits get their own lines. The final database summary goes to stdout.

Use `--replace` to publish a completed snapshot over an existing database while keeping the prior database at `DATABASE.previous`. Close the database first. A failed load leaves the existing database in place.

### Resume an interrupted load

Start the load with `--resume`, then rerun it with the same output path and options after an interruption, an expired token, or an exhausted request budget.

```sh
odatasql populate build/capture --out build/catalog.db \
  --resume --prompt-token --max-requests 1000
```

The loader keeps `DATABASE.resume.sqlite3` beside the output and commits each completed set and its checkpoint in the same SQLite transaction. Completed relationship reads and sets skipped by policy are also checkpointed. A resumed load reads only unfinished sets. A partially loaded set starts again at page one. The report lists prior completed sets under `resumed_sets`. Request totals and timings include prior committed work and the current invocation.

Resume checks the metadata and compiled schema hashes, service URL, set selection, query options, and load policies. It permits a fresh bearer token and a different request budget or pacing delay. Keep the same service account and data visibility throughout a resumed load. `fetch --resume` obtains a fresh capture first and checks it against the checkpoint.

The checkpoint contains staged service data. Keep it private. Publication runs the normal SQLite integrity and foreign-key checks on a copy and removes the staging database after success. A small reusable `DATABASE.resume.lock` file controls concurrent loads through a SQLite lock that releases when the process ends.

## Legacy JSON and schema changes

The loader reads paginated v3 JSON Light in full, minimal and no-metadata forms as well as verbose JSON. Use a custom `Accept` header if your service requires explicit negotiation.

```sh
odatasql populate build/capture --out build/catalog.db \
  --header 'Accept:application/json;odata=verbose'
odatasql diff previous.edmx build/capture
```

The v3 `annotation:StoreGeneratedPattern="Identity"` property annotation is retained in `mapping.json` under `store_generated_pattern` and in the raw facets. Population uses the key value supplied by the service.

The diff command accepts EDMX files, capture directories or generated recipes and reports changes to tables, columns, SQLite foreign keys and mapped relationships in JSON.

## Python API

`odatasql.populate.populate()` accepts `session=` for a caller-owned Requests session or `session_factory=` for sessions the loader closes. The population module also exposes `page_rows`, `flat_records`, `inferred_keys`, `resolve_keys`, `identity`, `insert_record`, and `encode_field`.

Pass a synchronous callback to receive immutable `ProgressEvent` objects.

```python
from pathlib import Path
from odatasql.populate import ProgressEvent, populate

def display(event: ProgressEvent) -> None:
    if event.kind == "page_read":
        print(event.set_name, event.page, event.row_count)

populate(Path("build/capture"), Path("build/catalog.db"), progress=display)
```

Events start with `phase_started` for preparation and a `plan` before remote reads. If relationship reads are planned, the `relationships` phase emits `relationship_started` and then `relationship_finished` or `relationship_failed` for each expansion. The `load` phase reports exclusions, then `set_started` followed by `set_loaded`, `set_skipped`, or `set_failed` for each attempted set. A `page_read` event counts records in a validated response page before inserts. A `retry_wait` event precedes backoff and a `paging_fallback` event precedes a retry with offset paging. The final `phase_started` events are `checks` and `publish`. Set outcomes describe staged work. A deferred constraint can cause a later `set_skipped` during checks.

Page and set positions start at one. Events contain counts, schema names, and sanitized causes. A callback exception aborts the load and is chained to a `ProgressCallbackError`.
