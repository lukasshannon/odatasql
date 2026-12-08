# Catalog v3

Compile this synthetic model from the repository root.

```sh
python -m odatasql compile examples/catalog-v3/metadata.edmx --out build/catalog-v3
sqlite3 build/catalog-v3.db ".read build/catalog-v3/schema.sql" ".read examples/catalog-v3/rows.sql"
```

[Generated property mapping](recipe/schema.html)
