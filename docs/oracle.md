# Oracle snapshots

Use `--dialect oracle` to choose Oracle independently of the source engine. A detected Oracle source also selects this target by default. Use `--dialect sqlite` for a portable SQLite snapshot instead. The ordinary `compile`, `populate` and `fetch` commands still target SQLite.

## Generate and inspect

Run from a checkout. The first example uses only local inputs. The second reads an authorized service using the root stored in a capture.

```sh
python -m pip install ".[oracle]"
odatasql reconstruct examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --rows examples/message-severity/rows --dialect oracle --schema messages --out build/oracle
odatasql reconstruct capture --with-data --prompt-token --dialect oracle --schema archive --out build/archive
```

Omit both row options for schema generation. The optional driver is only needed for loading and verification. Inspect `mapping.json` and `provenance.json` for proposed types, the final physical types after observing rows, source evidence and limitations. Protect the entire output directory as source data. Hex encoding is reversible. Only run trusted recipes. Checksums detect accidental changes but cannot authenticate a recipe.

## Load and verify

Provide a **dedicated empty owner** with CREATE SESSION, CREATE TABLE, CREATE SEQUENCE and adequate space quota on its default tablespace. Use AL32UTF8 and an ordinary unquoted username matching `--schema` (default ODATA). The loader creates no users on your existing server.

```sh
odatasql load build/oracle --prompt-connection
odatasql verify build/oracle --prompt-connection
```

Enter `oracle+tcps://messages:password@db.example:2484/service` with your own credentials, host and service name. Percent-encode special characters in credentials. Remote connections require TCPS with server name verification. For loopback only, `oracle://messages:password@127.0.0.1:1521/FREEPDB1` is also accepted. Use `--connection-stdin` with a secure credential pipe for automation.

On an empty schema the loader creates tables and deferred foreign keys, inserts explicit values, validates all references, then compares the catalog and every cell before committing data. For a nonempty schema it only verifies. See `verification.json` for counts, missing keys, unexpected rows, value differences by column and optional [behavior replay](behavior.md). Verification does not establish original sequence settings, check expressions, triggers, defaults or source isolation.

Oracle commits DDL separately. Failed imports may leave tables behind. Identity synchronization runs **after** the data commit. If it fails, verify the data and check identity limits before inserting new records. For a fresh attempt use another empty owner and regenerate with its name. The loader never drops existing objects.

For SQL*Plus, connect as the empty owner and run `@build/oracle/reconstruct.sql` once. This script commits after validating constraints. Run the separate verification command afterward. Unlike the Python loader it cannot compare values before committing.

## Storage decisions

- Integers and bounded decimals use NUMBER up to 38 digits. Signed decimal zero, excess precision and unsupported domains use text to preserve the exposed value. Text sorts lexically.
- Dates use DATE at midnight. Zoned timestamps use TIMESTAMP WITH TIME ZONE up to nine fractional digits. Verification compares the numeric offset as well as the instant. Higher precision and unsupported offsets use text. Indexed zoned timestamps use lexical keys.
- Oracle treats empty scalar strings as null. In VARCHAR2, an empty string becomes one SOH character and an initial SOH is doubled. Indexed RAW uses the same rule with a zero byte. Remove one leading escape when reading these columns. CLOB and BLOB use empty locators for empty values. SQL NULL remains distinct.
- Indexed text and binary are limited to 4,000 and 2,000 bytes respectively including escapes. Combined keys must also fit the server index limit. Identifiers over 128 UTF-8 bytes, embedded double quotes and uppercase ROWID are rejected.
- Direct CASCADE and SET NULL actions are supported. Other actions use deferred NO ACTION. Generated SQL reconstructs the exposed relational model. It cannot infer every original database rule.

## Test locally

Run `python -m pytest tests/output/test_oracle.py` for offline tests. For a disposable live check, review the [Oracle Free image and terms](https://container-registry.oracle.com/ords/ocr/ba/database/free) and run `odatasql load build/oracle --test-container` with a local Linux Docker engine. This pulls the Free Lite image, binds a random loopback port, creates a temporary owner with a 100 MB quota, loads and verifies, then removes the container.

The opt-in pytest cases use `ODATASQL_TEST_ORACLE` containing an administrator URI for a **disposable Oracle Free PDB only**. They create uniquely named test users with quota on SYSTEM and leave those users on the disposable server. Do not supply production credentials.
