# Northwind V4

Capture succeeds. Compilation rejects the Invoice.Discount floating-point key in this service's v4 metadata.

Run from the repository root.

```sh
python -m odatasql capture --service-url "https://services.odata.org/V4/Northwind/Northwind.svc/" --mode check --out build/northwind-v4/capture
python -m odatasql compile build/northwind-v4/capture --out build/northwind-v4/recipe
```

[Service root](https://services.odata.org/V4/Northwind/Northwind.svc/) · [OData reference services](https://www.odata.org/odata-services/)
