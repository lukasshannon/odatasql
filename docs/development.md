# Development checks

From the repository root, install the development tools and run the checks in PowerShell:

```powershell
python -m pip install -r requirements-dev.txt
$source = git ls-files '*.py'
python -m black --check $source
python -m ruff check $source
python -m mypy $source
python -m pytest -q
```

Use `python -m black $source` to format the package, utilities, and tests. Mypy checks all three against the Python 3.12 types. Ruff requires annotated function signatures and a docstring on every module. Public classes, methods, and functions in the package and utilities also need docstrings. In tests, use names that describe the behavior under test.

The repository includes synthetic v3 and v4 examples. For optional offline XSD validation, obtain `edm.xsd` and `edmx.xsd` from OASIS and pass their directory with `pwsh -File tools/validate_xsd.ps1 -SchemaDirectory PATH`. [OASIS CSDL schemas](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/schemas/)

## Cross-engine checks

Run `python -m pytest -q tests/output/test_cross_engine.py` from the checkout. The offline cases require no database drivers. They compare v1.2.1 SQL hashes, run SQLite integrity checks, trace XML declarations and check reproducibility, privacy and damaged recipes across targets. CI runs them again against the installed wheel outside the checkout.

To repeat the shared live fixture, install only the extras you intend to use. The following PowerShell example requires a local Linux Docker engine and access to pull the images.

```powershell
python -m pip install ".[postgresql,mysql]"
$env:ODATASQL_TEST_CONTAINERS = "postgresql,mysql,mariadb"
python -m pytest -q tests/output/test_cross_engine.py -k container_matrix
Remove-Item Env:ODATASQL_TEST_CONTAINERS
```

Add `oracle` with its optional driver after reviewing the [Oracle requirements](oracle.md). SQL Server Developer needs the ODBC driver, the `sqlserver` extra and explicit license acceptance. Only after accepting the [Developer terms](https://go.microsoft.com/fwlink/?linkid=2188370), set `ODATASQL_ACCEPT_SQLSERVER_EULA=Y` for this test process and include `sqlserver` or `azure-sql`. The Azure SQL case runs T-SQL on local SQL Server. For cloud validation, use a dedicated authorized Azure SQL database, run the same generated recipe with `load`, then `verify` and inspect the reports. For HANA, use the [separate disposable tenant instructions](hana.md#testing) and provide `ODATASQL_TEST_HANA` securely.

The shared test verifies three rows and fifteen cells per native target. Engine-specific test modules in `tests/output` add rollback, drift, identity or behavior cases. Their optional server settings are documented in each engine guide. Use disposable resources only. Never put real endpoints or passwords in committed fixtures.

## Source layout

- `odatasql/schema/` resolves XML metadata documents, namespaces, expressions and containers. The public EDM and CSDL classes are in `odatasql/edm.py` and `odatasql/csdl.py`.
- `odatasql/capture/` handles HTTP, discovery and capture manifests.
- `odatasql/sqlite/sources/` reads external and legacy schema inputs. `storage/` allocates tables and columns. `navigation/` implements relationship rules. `render/` generates the diagrams and property mapping.
- `odatasql/sqlite/recipe.py` compiles files or captures and publishes their outputs. `odatasql/cli.py` dispatches command-line requests.
