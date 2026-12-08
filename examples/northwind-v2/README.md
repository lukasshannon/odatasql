# Northwind V2

Captured and compiled into 26 entity tables. Use this service to compare legacy metadata with the v3 Northwind example.

Run from the repository root.

```sh
python -m odatasql capture --service-url "https://services.odata.org/V2/Northwind/Northwind.svc/" --mode check --out build/northwind-v2/capture
python -m odatasql compile build/northwind-v2/capture --out build/northwind-v2/recipe
```

[Service root](https://services.odata.org/V2/Northwind/Northwind.svc/) · [OData reference services](https://www.odata.org/odata-services/)
