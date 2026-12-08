# OData Demo V3

The captured metadata compiles into 10 entity tables and 5 relationships. The geography point has separate SQLite columns for coordinates and a per-value spatial reference identifier. CSDL 3.0 spells the variable SRID facet `Variable`. [Microsoft CSDL 3.0 schema](https://learn.microsoft.com/en-us/openspecs/windows_protocols/mc-csdl/b0a27701-ed08-41e1-8305-ef1943fc77be)

Run from the repository root.

```sh
python -m odatasql capture --service-url "https://services.odata.org/V3/OData/OData.svc/" --mode check --out build/odata-demo-v3/capture
python -m odatasql compile build/odata-demo-v3/capture --out build/odata-demo-v3/recipe
```

[Service root](https://services.odata.org/V3/OData/OData.svc/) · [OData reference services](https://www.odata.org/odata-services/)
