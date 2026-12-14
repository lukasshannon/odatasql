# MySQL and MariaDB snapshots

Choose `--dialect mysql` for MySQL 8.4 or `--dialect mariadb` for MariaDB 11.4. Both use InnoDB, UTF-8 and case-sensitive table names (`lower_case_table_names=0`). Detection and target selection are independent. The selected dialect determines decimal limits, text comparison rules and the Docker image.

## Generate a recipe

These examples run from a source checkout with Python 3.12 or later and SQLite 3.38 or later. Offline generation requires only the base package.

```sh
python -m pip install .
odatasql reconstruct examples/catalog-v4/metadata.edmx --dialect mysql --out build/catalog
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect mariadb --schema messages --out build/maria
```

The first example produces an empty schema. The second reads one local UTF-8 JSON Lines stream per entity set and includes four messages. For a completed capture, use the following command to read the service. Check its root before supplying credentials.

```sh
odatasql reconstruct capture --dialect mysql --schema snapshot_01 --with-data --prompt-token --out build/live
```

Use [behavioral probes](behavior.md) only on authorized services. The existing native extraction limits apply. Use closed, keyed root sets with unambiguous routes. Some owned and recursive collections are supported. Singletons, joined inheritance, open types and relationship link tables may require schema-only generation. The scripts and `values.jsonl` contain recoverable records. Keep them private.

## Load and verify

Install the same optional driver for both engines. The base package and the published v1.2.1 wheel do not include the driver.

```sh
python -m pip install ".[mysql]"
odatasql load build/maria --prompt-connection
odatasql verify build/maria --prompt-connection
```

Enter a server URI such as `mariadb://loader@127.0.0.1:3306` or `mysql://loader@127.0.0.1:3306` at the hidden prompt. Include a password after the username separated by a colon if needed. Percent-encode special characters in the user and password. Omit database paths and query options. For automation, pipe the URI from a credential manager using `--connection-stdin`. Remote connections use the system certificate trust store and hostname checking. Local loopback connections can run without TLS.

The target database is named by `--schema` (default `odata`). Use a dedicated new name. The loader needs permission to create that database, create and alter tables, establish references, insert rows and read them for verification. On an existing database, the loader only verifies. Verify with a read-only account if preferred.

For an isolated exercise with a local Linux Docker engine, run `odatasql load build/maria --test-container`. The tool selects the official `mariadb:11.4` or `mysql:8.4` image, binds a random loopback port, generates a temporary password and removes the instance after testing.

## Transactions and recovery

[MySQL](https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html) and [MariaDB](https://mariadb.com/docs/server/reference/sql-statements/transactions/sql-statements-that-cause-an-implicit-commit) commit database and table creation separately. The loader creates all tables and foreign keys before inserting rows. It temporarily suspends foreign-key checks on its own connection to accept cycles, restores them, and queries each relationship for unmatched references. Re-enabling checks alone would leave old violations undetected.

Before committing rows, the loader checks tables, types, collations, nullability, identity flags, ordered keys, delete actions, row counts and individual values. See `verification.json` and `verification.md`. A failed data transaction can leave an empty database and advanced identity counters. A failed schema operation can leave a partial schema. Review the failure and use a new database name for a fresh attempt. ODataSQL does not automatically delete the database. Verification does not establish the original sequence settings, check expressions, application logic, permissions or snapshot isolation across API requests.

For manual installation, execute `reconstruct.sql` in a fresh session with a client that stops on the first SQL error. Do not use a continue-on-error option. The script requires temporary table privileges for the reference check. Close the session on failure to roll back pending rows. The script commits before the separate CLI verification step. Use only trusted recipes. Checksums detect accidental changes.

## Value and schema decisions

- Exact decimals use up to 65 digits and a scale up to 30 in MySQL or 38 in MariaDB. Missing bounds, excessive digits, signed decimal zero and incompatible values use text. Text sorts lexically. Review the selected representation in `mapping.json`.
- Native dates and times use up to six fractional digits. Offset timestamps use a UTC DATETIME plus a named `offset_column` for the original zone. Earlier years and higher precision use text. Durations retain their exposed spelling.
- Text uses variable-width storage with `utf8mb4_0900_bin` on MySQL and `utf8mb4_nopad_bin` on MariaDB. These collations preserve case and trailing-space distinctions. They may differ from the source. Hex literals protect quotes, embedded NULs and line breaks. Binary values use VARBINARY or LONGBLOB. NULL and empty values remain distinct.
- Eligible integer identities use AUTO_INCREMENT with explicit source keys, including zero. Computed values are writable snapshots. Direct CASCADE, SET NULL and RESTRICT relationships are retained where exposed by the compiled layout. Trigger-based actions and SET DEFAULT use NO ACTION.
- The mapping records `physical_name` when a qualified or synthetic table name needs a portable replacement. Unbounded indexed fields use up to 191 characters or 764 bytes. Values that exceed those bounds or composite indexes exceeding 3,072 bytes fail before publication. Server row-size limits, packet limits and page-size settings may impose additional restrictions.

Run `python -m pytest tests/output/test_mysql.py tests/output/test_behavior.py` for offline coverage. To enable live tests, install the optional driver and securely set `ODATASQL_TEST_MYSQL` and/or `ODATASQL_TEST_MARIADB` to disposable server URIs. The tests create uniquely named databases and leave them on those disposable servers.
