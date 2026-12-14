# Comparing service and target behavior

Use a completed capture, a local EDMX plus `--service-url`, or a service root alone. The command needs network access to the authorized service. A capture supplies its original root, so check it before providing credentials.

```sh
odatasql reconstruct --service-url https://example.org/odata/ --prompt-token --dialect sqlserver --with-data --probe --probe-budget 12 --delay 2 --max-requests 500 --out build/snapshot
odatasql load build/snapshot --prompt-connection
odatasql verify build/snapshot --prompt-connection
```

In Python, pass `probe=True`, `probe_budget=12` and optionally `probe_errors=True` to `odatasql.reconstruct.reconstruct`. Local JSONL rows cannot be combined with online probing. The older `populate --probe` checks readability independently.

## Request policy

- The default is off. Each probe makes a serial GET with `$top=1` and a narrow `$select`. The runner never follows redirects or continuation URLs. It rejects method override headers and uses the same authentication, backoff and proxy controls as population.
- The runner uses the remaining request budget after discovery and optional population. Each attempt consumes both budgets. A zero probe budget issues no extra requests. The minimum wait is the greater of one second and the configured delay. Throttling and temporary outages use the population retry policy, including capped Retry-After. A 401 or persistent 429/503 stops further requests.
- Only `--probe --probe-errors` enables a final request for an unknown property. Use it only with authorization for intentional errors. The operator may log failed requests. Even valid expressions can fail on services with limited query support.
- One representative entity set is chosen deterministically, preferring nullable text and sampleable numeric and temporal properties. An empty or restricted set may yield little evidence. Results cannot be extrapolated to every property or entity set.
- Fixed predicates use synthetic literals. No sampled values are sent back as filters. The reader reuses decimal and temporal formats observed during population, requesting missing fields in the positive control. No headers, raw URLs, response bodies, keys or record values are copied into the probe report. Data artifacts still contain private records.

## Reading the results

Open `provenance.md` or inspect `behavior` in `provenance.json` (also `provenance.behavior` in `mapping.json`). The report records scope, budget, available requests, attempts, normalized signals and a list of probes. Each probe records its stable ID, category, description, set, selected property list, execution state, request count, outcome and, when available, HTTP status, result or reason. Recognized driver and product signals can inform the final assessment. Target selection precedes the probes. String comparisons alone carry no engine weight.

- A true predicate must return a record and a false predicate must return none. Otherwise filter comparisons remain unknown. A true comparison result means the displayed predicate matched. The tests compare case, accents, trailing spaces, mixed-case relative order, decimals differing at the sixteenth fractional digit and timestamps differing by 100 nanoseconds.
- For a nullable text field, ascending and descending reads must show opposite NULL endpoints to infer `nulls_first`. Equal endpoints leave the order unknown.
- `samples` records the observed encoding, significant digits and scale, or fractional seconds and time-zone representation. `reused_samples` names properties sampled during ordinary reads and `unsampled` lists missing formats. A sample cannot establish a column's maximum precision.
- SAP HANA, Oracle, MySQL, MariaDB, PostgreSQL, SQL Server and Azure SQL replay fixed SQL expressions during load and verify. See `behavior` in `verification.json`. SQLite replays its built-in default literal comparisons in memory during reconstruction and reports `behavior.verification`. SQLite timestamp precision is unknown because it has no equivalent native offset timestamp type.
- Each comparison reports source, target and status (`match`, `different` or `unknown`). Differences print in the CLI. They do not change the generated schema, roll back a valid snapshot or change the structural and data verification result. Review them before relying on equivalent sorting or filtering. The tests measure default expression semantics, which can differ from column-specific collations, conversions and application logic. The [SQLite profile](sqlite-profile.md) can apply an observed ASCII comparison rule to eligible columns. The default literal comparison results remain available for comparison.
