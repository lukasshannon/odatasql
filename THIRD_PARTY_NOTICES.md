# Third-party notices

ODataSQL's original code, fictional examples and generated files based on those examples use the repository's MIT license. The package wheel contains ODataSQL source and package metadata. Dependencies are obtained separately through their package managers and retain their own licenses and notices.

## Specifications and upstream examples

ODataSQL implements parts of the OData protocol and Common Schema Definition Language (CSDL). The standards, schemas and vocabulary documents are OASIS and their respective rightsholders' works. This repository refers users to the original documents. It does not distribute their XML schemas or vocabulary files. The optional PowerShell validator reads copies the user obtains from OASIS. Links to other sample services are provided for compatibility testing. Obtain their metadata and data from the upstream providers under applicable terms.

- [OASIS CSDL XML 4.01 and its copyright notice](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html)
- [OASIS vocabularies and repository terms](https://github.com/oasis-tcs/odata-vocabularies)
- [OData sample services](https://www.odata.org/odata-services/)

The fictional service responses in the tests and the simulated Choice catalog describe invented entities and values. They are examples of documented protocols.

## Separately installed or fetched software

| Software | Terms and upstream notices |
| --- | --- |
| Python | [Python Software Foundation license and bundled notices](https://docs.python.org/3/license.html) |
| SQLite | [Public-domain dedication and policy](https://sqlite.org/copyright.html) |
| Requests | [Apache License 2.0 and copyright information](https://github.com/psf/requests/blob/main/LICENSE) |
| Optional SAP HANA loader | [SAP HANA Python client and terms](https://pypi.org/project/hdbcli/). The proprietary driver is installed separately. Live tests require a separately licensed database, such as [SAP HANA Express](https://hub.docker.com/r/saplabs/hanaexpress). Neither SAP software nor images are distributed with ODataSQL. |
| Optional Oracle loader | [python-oracledb license](https://github.com/oracle/python-oracledb/blob/main/LICENSE.txt), [cryptography licenses](https://github.com/pyca/cryptography/blob/main/LICENSE), [Oracle Free image](https://container-registry.oracle.com/ords/ocr/ba/database/free) and [Oracle Free Use Terms](https://www.oracle.com/downloads/licenses/oracle-free-license.html). The driver and dependencies are installed separately. The optional test container is pulled separately. No Oracle software is bundled. |
| Optional MySQL and MariaDB loader | [PyMySQL license](https://github.com/PyMySQL/PyMySQL/blob/main/LICENSE), [cryptography licenses](https://github.com/pyca/cryptography/blob/main/LICENSE), [MySQL image](https://hub.docker.com/_/mysql) and [MariaDB image](https://hub.docker.com/_/mariadb). The driver, RSA dependencies and database servers are installed separately. No server or container images are redistributed. |
| Optional PostgreSQL loader | [Psycopg 3 and binary installation](https://www.psycopg.org/psycopg3/docs/basic/install.html), [Psycopg license](https://github.com/psycopg/psycopg/blob/master/LICENSE.txt), [PostgreSQL license](https://www.postgresql.org/about/licence/) and [official Docker image](https://hub.docker.com/_/postgres). Installed or pulled separately. No driver, database or image is bundled. |
| Optional SQL Server loader | [pyodbc license](https://github.com/mkleehammer/pyodbc/blob/5.5.0/LICENSE.txt), [Microsoft ODBC driver](https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server) and [SQL Server container terms and prerequisites](https://learn.microsoft.com/en-us/sql/linux/install-upgrade/quickstart-install-docker). Install separately. |
| Poetry Core | [MIT license and copyright notice](https://github.com/python-poetry/poetry-core/blob/main/LICENSE) |
| pytest, Black, mypy and Ruff | [pytest](https://github.com/pytest-dev/pytest/blob/main/LICENSE), [Black](https://github.com/psf/black/blob/main/LICENSE), [mypy and its bundled notices](https://github.com/python/mypy/blob/master/LICENSE), [Ruff and its bundled notices](https://github.com/astral-sh/ruff/blob/main/LICENSE) |
| Type stubs | [Typeshed Apache License 2.0](https://github.com/python/typeshed/blob/main/LICENSE) |
| Shapely for optional geometry operations | [BSD 3-Clause license](https://github.com/shapely/shapely/blob/main/LICENSE.txt). Upstream binaries can include GEOS. Its terms are available from the [GEOS copyright notice](https://github.com/libgeos/geos/blob/main/COPYING). |
| GitHub Actions | [Checkout](https://github.com/actions/checkout/blob/main/LICENSE), [Setup Python](https://github.com/actions/setup-python/blob/main/LICENSE), [Upload Artifact](https://github.com/actions/upload-artifact/blob/main/LICENSE) |

Installed distributions may include further dependencies or bundled components. Consult the installed distribution notices when redistributing them separately.

The Python ignore template is based on [GitHub's Python.gitignore](https://github.com/github/gitignore/blob/main/Python.gitignore), distributed under [CC0 1.0](https://github.com/github/gitignore/blob/main/LICENSE). It includes project-specific additions.
