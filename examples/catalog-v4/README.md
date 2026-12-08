# Catalog v4

Compile this synthetic model from the repository root.

```sh
python -m odatasql compile examples/catalog-v4/metadata.edmx --out build/catalog-v4
sqlite3 build/catalog-v4.db ".read build/catalog-v4/schema.sql" ".read examples/catalog-v4/rows.sql"
```

[Generated property mapping](recipe/schema.html)

Read the current purchase through its singleton binding and follow its foreign keys to the purchased item, inherited record, tags and comments. The lookup view displays the OData enum name when one exists. An unnamed state appears as its numeric value.

```sh
sqlite3 -header -column build/catalog-v4.db ".read examples/catalog-v4/current-purchase.sql"
```

| purchase_id | item_id | amount | state | label | tag | comment_id |
| --- | --- | --- | --- | --- | --- | --- |
| 10 | book | 4.250 | Open | Paperback | fiction | 1 |
