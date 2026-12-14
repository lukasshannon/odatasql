# OData to SQLite

## Source

See `source.documents` and `source.targets` in [mapping.json](mapping.json).

    Document 0 · entry
    EDMX 4.0 · http://docs.oasis-open.org/odata/ns/edmx
    ODataVersion="4.0"
    Schema Example · EDM http://docs.oasis-open.org/odata/ns/edm · alias E
    Schema Other · EDM http://docs.oasis-open.org/odata/ns/edm · alias none
    Container Example.Service · Name="Service"

    Namespace declarations
    Node 0 · edmx = http://docs.oasis-open.org/odata/ns/edmx
    Node 4 · e = http://docs.oasis-open.org/odata/ns/edm
    Node 32 · (default) = http://docs.oasis-open.org/odata/ns/edm

    Pass-through annotations by expanded name
    1 × {http://docs.oasis-open.org/odata/ns/edm}Annotation

    Example.Item · EntityType · node 9
    {http://docs.oasis-open.org/odata/ns/edm}Annotation Term="Core.Description" String="A catalog item."

## Engine provenance

Source unknown. SQLite is the fallback. No identifying evidence.
Selected source **sqlite** (defaulted). Target **sqlite**.
Framework unknown.

Scores rank evidence. Higher scores indicate stronger support.


| OData declaration (input) | SQLite storage (output) |
|---|---|
| Entity type <code>Example.Record</code> | Table <code>Record</code> |
| Entity type <code>Example.Item</code> | Joined tables <code>Record</code> + <code>Item</code> |
| Entity type <code>Example.Purchase</code> | Table <code>Purchase</code> |
| Entity type <code>Other.Comment</code> | Table <code>Comment</code> |
| Collection <code>Example.Item.Tags</code> | Owned table <code>Item__Tags</code> |
| Enum type <code>Example.State</code> | Lookup view <code>@enum/Example.State</code> |
| Singleton <code>Example.Service/CurrentPurchase</code> | Binding table <code>@singleton/Example.Service/CurrentPurchase</code> |

## SQLite tables and foreign keys

PK marks a primary key. PK1 and PK2 give its column order. FK numbers identify arrows within each source table. FK1.1 and FK1.2 are the ordered columns of one foreign key. A question mark marks a nullable table column. An equals sign introduces its SQL default.

```mermaid
flowchart BT
    n0["<b>@enum/Example.State</b><br/>SQLite view<br/>ordinal<br/>name<br/>value<br/>is_canonical"]
    n1["<b>@singleton/Example.Service/CurrentPurchase</b><br/>SQLite table<br/><b>PK</b> · @slot · INTEGER = 1<br/><b>FK1.1</b> · target_@set · TEXT<br/><b>FK1.2</b> · target_Id · INTEGER"]
    n2["<b>Comment</b><br/>SQLite table<br/><b>PK</b> · Id · INTEGER<br/><b>FK1.1</b> · Other.Comment.Purchase_@set · TEXT?<br/><b>FK1.2</b> · Other.Comment.Purchase_Id · INTEGER?"]
    n3["<b>Item</b><br/>SQLite table<br/><b>PK / FK1</b> · Id · TEXT<br/>Amount · TEXT?<br/>State · INTEGER = 1<br/>Details__present · INTEGER = 0<br/>Details__Label · TEXT?"]
    n4["<b>Item__Tags</b><br/>SQLite table<br/><b>PK1 / FK1</b> · owner__Id · TEXT<br/><b>PK2</b> · ordinal · INTEGER<br/>value · TEXT"]
    n5["<b>Purchase</b><br/>SQLite table<br/><b>PK2</b> · Id · INTEGER<br/><b>FK1</b> · ItemId · TEXT<br/><b>PK1</b> · @set · TEXT"]
    n6["<b>Record</b><br/>SQLite table<br/><b>PK / FK1</b> · Id · TEXT"]
    n1 -->|"FK1 · target_@set, target_Id → @set, Id"| n5
    n2 -->|"FK1 · Other.Comment.Purchase_@set, Other.Comment.Purchase_Id → @set, Id"| n5
    n3 -->|"FK1 · Id → Id · on delete cascade"| n6
    n4 -->|"FK1 · owner__Id → Id · on delete cascade"| n3
    n5 -->|"FK1 · ItemId → Id"| n3
    n6 -->|"FK1 · Id → Id"| n3
    n3 -. "State → value (enum lookup)" .-> n0
```
