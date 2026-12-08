# Recursive outlines

Each outline has an ordered collection of sections. Each section has a title and an ordered collection of subsections of the same complex type. The English and French outlines share a code and reuse node IDs. The pair of code and locale identifies their owner.

From the repository root, compile the metadata and open a new database.

```sh
python -m odatasql compile examples/recursive-outline/metadata.edmx --out build/outline
sqlite3 build/outline/example.db
```

In the SQLite shell, load the generated schema and sample rows, then read both outlines in document order.

```text
.read build/outline/schema.sql
.read examples/recursive-outline/rows.sql
.headers on
.read examples/recursive-outline/read-outline.sql
```

The query joins on both owner columns and the parent node ID. It sorts by the sequence of sibling ordinals from the root, padding each ordinal to 19 digits so that slot 2 precedes slot 10. In the English outline, Getting started appears first and Requirements appears two levels below it. Open `build/outline/schema.html` to inspect the position views. Expand **Read recursive items in SQLite** on the section table to get the generated traversal query, including every stored column.
