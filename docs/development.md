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

## Source layout

- `odatasql/schema/` resolves XML metadata documents, namespaces, expressions and containers. The public EDM and CSDL classes are in `odatasql/edm.py` and `odatasql/csdl.py`.
- `odatasql/capture/` handles HTTP, discovery and capture manifests.
- `odatasql/sqlite/sources/` reads external and legacy schema inputs. `storage/` allocates tables and columns. `navigation/` implements relationship rules. `render/` generates the diagrams and property mapping.
- `odatasql/sqlite/recipe.py` compiles files or captures and publishes their outputs. `odatasql/cli.py` dispatches command-line requests.
