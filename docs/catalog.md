# Catalog example

The [OData catalog](../examples/catalog-v4/metadata.edmx) produces four entity tables, two supporting tables, and one enum view. Each solid arrow runs from a foreign key to its referenced primary key. The dotted arrow shows the enum lookup.

Open the [side-by-side catalog HTML](../examples/catalog-v4/recipe/schema.html) locally to follow individual OData properties into SQLite columns. The [generated diagram](../examples/catalog-v4/recipe/schema.md) pairs source declarations with storage objects before showing the SQL relationships.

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

The generated SQL limits `Record.Id` and `Item.Id` to 40 characters, validates `Item.Amount` as an exact decimal with precision 12 and scale 3, requires a nonnegative tag ordinal, and fixes the singleton slot at 1.

- **Inheritance.** Writing to the `Items` entity set creates a `Record` row and an `Item` row with the same ID. The reverse foreign key from `Record` to `Item` is checked at commit because `Record` is abstract and `Item` is its only concrete subtype in this catalog.
- **Values and related entities.** An item’s optional `Details` value uses two columns so an absent value can be distinguished from a present value with a null label. Its `Tags` collection stores one string per owned row. Its `Purchases` navigation uses the required `Purchase.ItemId` foreign key, so all purchases of an item can be retrieved with one join.
- **Purchase identity.** `@set` identifies the resource scope for a purchase. The `Purchases` entity set and the `CurrentPurchase` singleton can therefore have distinct rows with the same numeric ID. A comment’s generated columns `(Other.Comment.Purchase_@set, Other.Comment.Purchase_Id)` reference `Purchase(@set, Id)` in that order. Both columns can be null together. The singleton binding uses `(target_@set, target_Id)` to reference the same key.
- **Enum lookup.** The view `@enum/Example.State` exposes `ordinal`, `name`, `value`, and `is_canonical`. `Item.State` stores the integer value, with `Open = 1` and `Closed = 2`. The view has no foreign key. [Generated SQL](../examples/catalog-v4/recipe/schema.sql) · [Mapping report](../examples/catalog-v4/recipe/mapping.json)
