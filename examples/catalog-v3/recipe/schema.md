# OData to SQLite

## Source

See `source.documents` and `source.targets` in [mapping.json](mapping.json).

    Document 0 · entry
    EDMX 1.0 · http://schemas.microsoft.com/ado/2007/06/edmx
    Schema Example · EDM http://schemas.microsoft.com/ado/2009/11/edm · alias E
    Container Example.Service · Name="Service"

    Namespace declarations
    Node 0 · edmx = http://schemas.microsoft.com/ado/2007/06/edmx
    Node 2 · (default) = http://schemas.microsoft.com/ado/2009/11/edm

## Engine provenance

Source unknown. SQLite is the fallback. No identifying evidence.
Selected source **sqlite** (defaulted). Target **sqlite**.
Framework unknown.

Scores rank evidence. Higher scores indicate stronger support.


| OData declaration (input) | SQLite storage (output) |
|---|---|
| Entity type <code>Example.Item</code> | Table <code>Item</code> |
| Entity type <code>Example.Purchase</code> | Table <code>Purchase</code> |

## SQLite tables and foreign keys

PK marks a primary key. PK1 and PK2 give its column order. FK numbers identify arrows within each source table. FK1.1 and FK1.2 are the ordered columns of one foreign key. A question mark marks a nullable table column. An equals sign introduces its SQL default.

```mermaid
flowchart BT
    n0["<b>Item</b><br/>SQLite table<br/><b>PK</b> · Id · INTEGER"]
    n1["<b>Purchase</b><br/>SQLite table<br/><b>PK</b> · Id · INTEGER<br/><b>FK2</b> · ItemId · INTEGER<br/><b>FK1</b> · Example.Archive_Id · INTEGER"]
    n1 -->|"FK1 · Example.Archive_Id → Id"| n1
    n1 -->|"FK2 · ItemId → Id"| n0
```
