# OData Demo V4

Capture succeeds. Compilation currently rejects the service's SRID spelling `Variable`.

Run from the repository root.

```sh
python -m odatasql capture --service-url "https://services.odata.org/V4/OData/OData.svc/" --mode check --out build/odata-demo-v4/capture
python -m odatasql compile build/odata-demo-v4/capture --out build/odata-demo-v4/recipe
```

[Service root](https://services.odata.org/V4/OData/OData.svc/) · [OData reference services](https://www.odata.org/odata-services/)
