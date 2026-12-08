# SAP CAP Bookshop

Books, authors and the catalog service. Follow the [upstream project](https://github.com/capire/bookshop) to run its service and seed data locally. Use the service URL printed at startup if it differs from the example below. These commands require the running upstream server.

```sh
python -m odatasql capture --service-url http://localhost:4004/odata/v4/browse --mode check --out build/sap-bookshop/capture
python -m odatasql compile build/sap-bookshop/capture --out build/sap-bookshop/recipe
```
