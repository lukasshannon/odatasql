# Primitive type mappings

Each EDM primitive has a Python class with its qualified OData name, value definition, SQLite representation, and conversion methods. The schema compiler uses the same registry as callers that bind and read values. The table below summarizes the storage families. [Primitive classes](../odatasql/edm.py) · [CSDL declaration classes](../odatasql/csdl.py) · [OASIS primitive type definitions](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_PrimitiveTypes)

A CSDL `TypeDefinition` specializes a primitive. For example, a named decimal can declare `Precision="4"` once and each property can choose its own scale. The compiler exposes these declarations through `Model.type_definitions` in Python and `type_definitions` in the recipe mapping. Each definition lists its physical columns, including collection items. For a named point type, each entry identifies the coordinate, variable SRID or presence marker stored in that column. Unused types have an empty column list. The compiler checks facet applicability before flattening complex values, including the item types of collections. The error names the offending declaration if a property repeats a facet already set on its type or supplies a facet that cannot constrain its values. [CSDL type definitions](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_TypeDefinition)

| EDM family | SQLite representation |
| --- | --- |
| Boolean and signed/unsigned integers | INTEGER with range checks |
| String | Unicode TEXT |
| GUID | Lowercase UUID text in 8-4-4-4-12 form. `Guid.from_literal` reads an OData GUID in either hex case, and `Guid.to_sql` formats a Python UUID for storage. |
| Binary and Stream | BLOB containing the bytes |
| Decimal | Base-ten TEXT; bind a Python Decimal or decimal string |
| Single and Double | STRICT ANY column. Direct writes must fit the declared IEEE format exactly. The codec uses text tokens for NaN, infinities, and negative zero. Single rounds input to binary32 before binding. |
| Date, date-time, time of day, duration | ISO text retaining fractional seconds and offsets. Legacy DateTime and Time have separate classes. |
| GeographyPoint and GeometryPoint | Named X, Y, optional Z and M columns, plus SRID when variable |
| Other geographic and planar primitives | SRID-prefixed extended well-known text (EWKT) in the named spatial property column, including the shape for base-family values |

For example, use the same descriptor on both sides of a database write:

```python
from decimal import Decimal
from odatasql.edm import PRIMITIVES

amount = PRIMITIVES["Edm.Decimal"]
bound = amount.to_sql(Decimal("123456789.001"))
connection.execute("UPDATE Item SET Amount = ? WHERE Id = ?", (bound, item_id))
stored, = connection.execute("SELECT Amount FROM Item WHERE Id = ?", (item_id,)).fetchone()
assert amount.from_sql(stored) == Decimal("123456789.001")
```

Codecs operate on decoded, non-null primitive values. Bind Python `None` for a nullable SQL value. The temporal codecs validate calendar dates.

Point codecs use a mapping of coordinate names to values. Other spatial properties store EWKT. The generated column checks the decimal SRID, the complete shape name, and whether a coordinate expression or `EMPTY` follows. A fixed SRID compares by numeric value, including leading zeros. A variable SRID accepts any nonnegative decimal identifier. `FULLGLOBE` is accepted on the base `Edm.Geography` type. The coordinate text is preserved, including dimensional qualifiers such as `M` or `ZM`. To check the property's SRID before binding, pass its facets to the EWKT codec, for example `GeometryLineString.to_sql(value, facets={"SRID": "3857"})`. Coordinate syntax, topology, and spatial predicates require a geometry parser. [EWKT representations](https://postgis.net/docs/using_postgis_dbmanagement.html#EWKB_EWKT)

For code that inspects descriptors, `Spatial` identifies every spatial type, `Point` identifies coordinate-column storage, and `SpatialText` identifies EWKT storage. Custom EWKT descriptors can inherit the encoder and decoder from `SpatialText`. For scalar types such as GUIDs and timestamps, use the descriptor's `sql_type` to inspect its SQLite storage class.

Pass the same property facets to the point codec when binding and reading coordinates. For example, `GeographyPoint.to_sql({"X": 1, "Y": 2, "SRID": 4326}, facets={})` returns the two coordinate values. `GeographyPoint.from_sql({"X": 1, "Y": 2}, facets={})` restores SRID 4326 from the geography default. With `facets={"SRID": "variable"}`, each point carries its own nonnegative Int32 SRID column. The presence marker in the mapping identifies a null point before decoding. Omitting the `facets` argument preserves the SRID supplied by the caller. [CSDL SRID facet](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_SRID)

### String lengths and ASCII properties

`Edm.String` columns store the original text. SQLite checks `MaxLength` in Unicode code points, including U+0000. For example, a supplementary character takes one position, and a letter followed by a combining accent takes two. A property with `Unicode="false"` accepts the ASCII range U+0000 through U+007F. Binary and stream limits count bytes. [OASIS CSDL facets](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/odata-csdl-xml-v4.01.html#sec_MaxLength)

SQLite's `length` and `GLOB` stop at U+0000. For values containing that character, the recipe counts through the end of the text and uses insert and update triggers to enforce ASCII across the entire value when the property requires it. The checks work with UTF-8, UTF-16LE and UTF-16BE database encodings using core SQLite functions. [SQLite text functions](https://sqlite.org/lang_corefunc.html#length)

### Allowed values

The compiler turns constant `Org.OData.Validation.V1.AllowedValues` lists into SQLite constraints for strings, binary values, booleans, integers, GUIDs, floating-point values, decimals, durations, dates, times of day and timestamps with offsets. For example, a string list containing `open` and `closed` rejects an insert or update to `pending`. The mapping report lists each enforced annotation target, table and column under `allowed_values`. [OData Validation vocabulary](https://oasis-tcs.github.io/odata-vocabularies/vocabularies/Org.OData.Validation.V1.html#AllowedValues)

In `mapping.json`, `allowed_value_domains` lists each supported constant domain by annotation target. It records the underlying primitive type and each literal’s CSDL expression kind and text in declaration order. An unqualified, constant `Core.Description` on a value record appears beside that value in HTML and in its `description` field in JSON. Qualified constant descriptions appear under their qualifier names in `qualified_descriptions`. For example, decimal `1.200` retains its trailing zeros, and a `Null` expression remains distinguishable from an empty string.

The compiler reads inline and out-of-line annotations, including annotations imported from other metadata documents. A restriction on a named type applies to its stored properties and collection items. A restriction on a declared property further narrows its values. An empty list admits no value. A record with `<Null/>` or an omitted `Value` admits SQL NULL when the property is nullable. A missing enclosing complex value or unspecified open property bypasses its member check. Defaults are checked at compile time.

Timestamp lists compare UTC instants to the picosecond. For example, an allowed timestamp of `2000-03-01T00:15:00+01:00` admits a stored value of `2000-02-29T23:15Z`. Ordinary timestamp columns preserve the submitted text and enforce the property's precision. In the annotation itself, CSDL requires seconds and an explicit timezone. [CSDL timestamp expressions](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_DateTimeOffset)

Duration lists compare elapsed seconds. For example, a list containing `P1D` admits `PT24H` and `PT1440M`. Insert and update triggers perform exact integer arithmetic in stock SQLite, including for intervals larger than a 64-bit integer. Ordinary duration columns retain the supplied units and fractional spelling. The annotation constant follows the XML Schema day-time duration syntax. [CSDL duration expressions](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Duration)

Expand **AllowedValues coverage** in `schema.html` to follow a constraint to its SQLite column or see why an annotation requires application evaluation. The `unmapped_allowed_values` list identifies constant annotations with no corresponding column in this recipe. For example, a restriction on a complex type member appears here when no entity uses that complex type. Once an entity uses it, the report lists the constrained column under `allowed_values`.

The report also lists restrictions on operation parameters under `application_allowed_values`. For a parameter or return value declared with a named type that has a constant list, the entry identifies the type in `type_definition` and specifies whether the restriction applies to the scalar value or each collection item. Return values use the `$ReturnType` target. Each target includes its function or action overload so callers can apply the restriction to the correct invocation. [CSDL annotation targets](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Target)

Read `application_allowed_values` for qualified or dynamic lists, context-specific property targets, annotations on whole collections and types that require another comparison, such as spatial values. When a context-specific annotation overrides a property declaration, the report identifies both targets so the loader can apply the appropriate list to each row.

### Binary values and defaults

For an OData v2 JSON payload, use `Binary.from_base64(value)` when loading a BLOB and `Binary.to_base64(data)` when writing JSON. For example, the JSON string `"+/8="` and the legacy CSDL default `0xfbff` produce the same two bytes in SQLite. [OData v2 JSON primitive types](https://www.odata.org/documentation/odata-version-2-0/json-format/)

For an OData v4 `Edm.Binary` payload, decode the base64url text with `Binary.from_base64url(value)` and bind the returned bytes. Use `Binary.to_base64url(data)` to serialize a stored value. The decoder accepts padded and unpadded spellings. An empty string represents zero bytes. [OData v4.01 binary grammar](https://docs.oasis-open.org/odata/odata/v4.01/os/abnf/odata-abnf-construction-rules.txt)

A binary property with `DefaultValue="AP8"` gets the SQLite default `X'00ff'`. Omitting the column on insert stores those bytes. An explicit SQL null retains its usual nullability semantics. The compiler also reads the `0x`-prefixed hexadecimal defaults used by legacy Entity Framework metadata. It tests emitted column defaults against their SQLite constraints before publishing the recipe. [CSDL default values](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/odata-csdl-xml-v4.01.html#sec_DefaultValue) · [Entity Framework binary parser](https://github.com/dotnet/ef6/blob/main/src/EntityFramework/Core/SchemaObjectModel/ScalarType.cs)

### Enumeration values

Enumeration properties use SQLite `INTEGER` columns with the range of the declared underlying EDM type. For example, if `Read=1` and `Write=2`, the flags value `Read,Write` binds as `3`. Aliases with the same member value compare equal in primary keys, foreign keys, and ordinary queries. Numeric wire values with no declared name also round-trip. The `enumerations` section of `mapping.json` lists each type's members and its physical columns, including collection items and inferred references. [OASIS CSDL XML §10](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/odata-csdl-xml-v4.01.html#sec_EnumerationType) · [OData JSON §7.1](https://docs.oasis-open.org/odata/odata-json-format/v4.01/odata-json-format-v4.01.html#sec_PrimitiveValue)

An enum field in an entity's `properties` or a collection's `item_properties` reports its `underlying_type` and the qualified `enumeration` name. Use that name as the key in `mapping.json`'s `enumerations` section, including when the property uses a namespace alias.

Each enumeration’s `view` in the mapping exposes its member `name`, integer `value`, and zero-based declaration `ordinal`. The first declared name for each integer has `is_canonical = 1`, matching the Python codec. A left join on that row keeps one result per entity, including entities with an unnamed value.

```sql
SELECT i.Id, i.State, s.name
FROM Item AS i
LEFT JOIN "@enum/Example.State" AS s ON s.value = i.State AND s.is_canonical = 1;
```

For a flags enumeration, look up the requested member by name and use `(stored_value & requested_value) = requested_value`. This tests every requested bit and returns SQL NULL for a null operand. [OData `has` operator](https://docs.oasis-open.org/odata/odata/v4.01/os/part2-url-conventions/odata-v4.01-os-part2-url-conventions.html#sec_has)

Loaders can use the codec from the compiled model. For a nullable property, bind Python `None` directly for an OData null.

```python
from pathlib import Path
from odatasql.sqlite.model import Model

model = Model(Path("examples/catalog-v4/metadata.edmx").read_bytes())
state = model.enums["Example.State"]
stored = state.to_sql("Open")      # 1
wire_value = state.from_sql(stored)  # "Open"
```

To migrate an older database that stored member names as text, generate a fresh recipe and pass the old column values through `to_sql` while copying rows. Resolve any old key rows whose names map to the same numeric value before inserting them.

### Planar geometry queries

Install the optional query dependency with `python -m pip install "shapely>=2.1,<3"`. Register the functions on each SQLite connection that queries an `Edm.Geometry` property. Creating the database and storing the values still work with standard Python and SQLite.

For example, suppose `Site.Boundary` is a polygon and `Site.At` is a point with a variable SRID. Use the coordinate and SRID column names from the mapping report. For a fixed-SRID point, pass its declared SRID as the first argument.

```python
from odatasql.sqlite.spatial import register_geometry_operations

register_geometry_operations(connection)
rows = connection.execute("""
    SELECT Id FROM Site
    WHERE odata_geometry_contains(
        Boundary, odata_geometry_point(At__SRID, At__X, At__Y)
    )
""").fetchall()
```

`odata_geometry_is_valid(value)` returns 1 for a parseable, topologically valid planar geometry, 0 for invalid input, and SQL NULL for NULL. A self-intersecting polygon fails this check. Empty geometries pass. Use `odata_geometry_intersects(a,b)` to include boundary contact. A point on a polygon boundary intersects it and fails the containment test.

`odata_geometry_distance(a,b)` returns the shortest XY distance in the coordinate system's units. All three binary functions propagate NULL and require valid EWKT values with matching SRIDs. Invalid operands or differing SRIDs raise a SQLite query error. Empty geometries give false for the two predicates and NULL for distance. The functions use planar XY topology, ignore Z and M for measurements, and perform no reprojection or OData winding checks. Geographic properties require geodetic operations. [Shapely coordinate systems](https://shapely.readthedocs.io/en/stable/manual.html#coordinate-systems)

### Decimal keys and queries

A field with a `key_codec` entry in `mapping.json` requires the named Python conversion before binding its value. For a decimal this is `odatasql.edm.Decimal.to_sql_key`. This also applies to fields compared by a referential constraint, even when the field is outside the primary key. For example, a declared default of `0002.500` on such a field stores `2.5` on insertion and after a `SetDefault` delete action.


In v4 XML metadata, omitting the decimal `Scale` facet gives the property a scale of zero. Use an explicit scale for fractional values. The compiler also applies scale and precision from a named type definition to its properties and collection items.

Use `from odatasql.edm import Decimal` and bind decimal primary keys and their references with `Decimal.to_sql_key(value)`. It converts equivalent spellings such as `1.00` and `01.0` to `1` and signed zero to `0`. Generated key columns enforce this spelling in stock SQLite. Ordinary decimal properties keep their scale. When rebuilding an older database, check existing keys for numeric duplicates and apply the same conversion to referencing rows during import.

For `Scale="floating"`, the compiler checks significant digits. It uses IEEE decimal32, decimal64, and decimal128 exponent limits for precisions 7, 16, and 34 respectively, including subnormal values. Other declared precisions limit significant digits only. The codec expands scientific notation to decimal text before binding.

Register the optional query operations on each Python connection where you need exact decimal arithmetic or ordering.

```python
from odatasql.sqlite.decimals import register_decimal_operations

register_decimal_operations(connection)
connection.execute("SELECT Amount FROM Item ORDER BY Amount COLLATE ODATA_DECIMAL")
connection.execute("SELECT odata_decimal_add(Amount, ?) FROM Item", ("0.01",))
connection.execute("SELECT odata_decimal_sum(Amount) FROM Item")
```

The collation compares decimal text numerically and groups equivalent spellings together. For floating-scale decimals its order is negative infinity, finite values, positive infinity, then NaN. Addition and summation accept stored decimal text or SQLite integers and return exact decimal text. Addition propagates SQL NULL. The aggregate skips NULL and returns NULL when it has no values to sum.

### Floating-point queries

Register the floating-point operations on each Python connection that queries `Edm.Single` or `Edm.Double` columns. They accept SQLite numbers, the stored tokens `-0`, `NaN`, `INF`, and `-INF`, and SQL NULL. Encode parameters with `Single.to_sql` or `Double.to_sql`, including NaN parameters, so SQLite receives the intended value.

When importing older recipes, check values written directly to SQLite. For example, `16777217` needs rounding for an `Edm.Single`, and `9007199254740993` needs rounding for an `Edm.Double`. The new schema rejects both raw writes. If rounding is intended, bind the result of the property's codec. [CSDL primitive types](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_PrimitiveTypes)

```python
from odatasql.sqlite.floats import register_float_operations

register_float_operations(connection)
connection.execute("SELECT Value FROM Sample ORDER BY odata_float_order_key(Value)")
connection.execute("SELECT Id FROM Sample WHERE odata_float_eq(Value, ?)", ("-0",))
connection.execute("SELECT odata_float_sum(Value), odata_float_avg(Value) FROM Sample")
```

For OData filters, `odata_float_eq(a,b)` treats both signs of zero as equal and two nulls as equal. NaN compares unequal to every value, including itself. `odata_float_lt(a,b)` returns false when either operand is NaN or null. For sorting and grouping, the sort key places null first, followed by negative infinity, finite numbers, positive infinity, and NaN. Both zeros share a sort key. NaN's position is a convention of this library. [OData comparison operators](https://docs.oasis-open.org/odata/odata/v4.01/os/part2-url-conventions/odata-v4.01-os-part2-url-conventions.html#sec_LogicalOperators)

Sum and average ignore nulls and return SQL NULL for an empty or all-null group. They accumulate the represented values exactly and round the final result once to binary64. Opposite infinities or any NaN produce the stored NaN token. A group containing only negative zeros keeps its sign. [OData aggregation methods](https://docs.oasis-open.org/odata/odata-data-aggregation-ext/v4.0/cs03/odata-data-aggregation-ext-v4.0-cs03.html)

### Calendar dates

An `Edm.Date` column stores Gregorian dates as text and validates each write in SQLite, including leap days and signed, extended years. Ordinary columns preserve the supplied year-zero spelling. Bind date keys and referential constraint values with `Date.to_sql_key(value)`, which writes `-0000-02-29` as `0000-02-29`. Before importing existing data, check for invalid dates and duplicate keys after normalization. [OData date grammar](https://docs.oasis-open.org/odata/odata/v4.01/os/abnf/odata-abnf-construction-rules.txt)

Call `register_temporal_operations(connection)` and use `ORDER BY Recorded COLLATE ODATA_DATE` for chronological order across negative and extended years. Use the same collation in comparisons and date indexes.

### Legacy local timestamps

For legacy `Edm.DateTime` properties, store the local date and clock as text, for example `2000-02-29T23:59:59.123`. SQLite checks the Gregorian date, clock fields and declared fractional precision on every write. A default follows the same rules. Seconds are optional, and offsets belong to `Edm.DateTimeOffset`. With no declared precision, the compiler keeps the codec's supported range of zero through twelve fractional digits. Recompile an older recipe to generate these checks for a new database.

For duration-form legacy `Edm.Time`, an explicit `Precision` limits fractional-second digits in both defaults and SQLite writes. At `Precision="3"`, `PT1.001S` fits and `PT1.0001S` exceeds the limit. The XML Schema spellings `PT.5S` and `PT1.S` are preserved and have one and zero fractional digits, respectively. When the facet is omitted, odatasql preserves the supplied fractional digits. Legacy CSDL declares the facet as a nonnegative integer. [CSDL 2.0 schema](https://learn.microsoft.com/en-us/openspecs/windows_protocols/mc-csdl/59d51c80-0cb7-4d18-80cb-ee2c3a4dcdf3) · [CSDL 3.0 schema](https://learn.microsoft.com/en-us/openspecs/windows_protocols/mc-csdl/b0a27701-ed08-41e1-8305-ef1943fc77be)

Bind legacy time keys and foreign keys with `odatasql.edm.Time.to_sql_key(value)`. Both `PT1M` and `PT60.0S` identify the SQLite key `PT60S`. Ordinary time columns retain the supplied units and fractional digits. Register `odatasql.sqlite.temporal.register_temporal_operations(connection)` and use `ORDER BY Clock COLLATE ODATA_TIME` for numeric ordering. The same collation in an equality predicate matches equivalent spellings and can use an index declared with `COLLATE ODATA_TIME`. Before migrating an existing database, check for keys that become equal after conversion, then convert the corresponding references during import.

Bind legacy timestamp keys and foreign keys with `DateTime.to_sql_key(value)`. For example, both `2000-02-29T12:00` and `2000-02-29T12:00:00.000` become `2000-02-29T12:00:00`. When migrating older data, check for keys that become duplicates and convert their references before loading the new tables.

To query ordinary legacy timestamps by local date and time, call `register_temporal_operations(connection)`. Use `ORDER BY Recorded COLLATE ODATA_DATETIME` for chronological sorting or `WHERE Recorded = ? COLLATE ODATA_DATETIME` for equality. An index on `Recorded COLLATE ODATA_DATETIME` uses the same ordering, including for years before zero and fractions down to one picosecond.

### Timestamp keys and queries

Bind `Edm.DateTimeOffset` keys and their references with `DateTimeOffset.to_sql_key(value)` from `odatasql.edm`. The key is UTC text with explicit seconds and up to twelve fractional digits. New recipes enforce this format in SQLite. Ordinary timestamp columns retain the supplied offset and fractional digits. When importing older keys, check for duplicate instants and convert referencing rows with the same codec.

For OData v4 timestamp properties, an omitted `Precision` means whole seconds. SQLite validates the calendar day, clock, and zone on every write. When migrating older recipes, check fractional timestamps against the declared precision before copying rows. Legacy timestamp properties with omitted precision retain the compiler’s previous twelve-place limit. [CSDL precision](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Precision)

For equality, chronological ordering, and grouping on an existing timestamp column, register the collation on the querying Python connection.

```python
from odatasql.sqlite.temporal import register_temporal_operations

register_temporal_operations(connection)
connection.execute("SELECT At FROM Event ORDER BY At COLLATE ODATA_DATETIMEOFFSET")
```

The collation accepts validated OData offset timestamps, including year zero and negative years. Comparisons distinguish instants one picosecond apart.

### Duration keys and queries

`Edm.Duration` stores an elapsed interval in days, hours, minutes, and seconds. Ordinary columns retain the supplied spelling. SQLite checks the unit order and the number of digits after the decimal point. Omitted `Precision` means whole seconds. Set `Precision="12"` to distinguish picoseconds. [OData duration grammar](https://docs.oasis-open.org/odata/odata/v4.01/os/abnf/odata-abnf-construction-rules.txt) · [CSDL precision](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Precision)

Bind duration keys and references with `Duration.to_sql_key(value)`. For example, `P1D`, `PT24H`, and `PT1440M` all encode as `PT86400S`. Before migrating existing data, check for invalid durations and duplicate keys under this conversion, then convert the matching foreign keys. Call `register_temporal_operations(connection)` to compare ordinary columns by elapsed time with `ORDER BY Delay COLLATE ODATA_DURATION`.

### Time-of-day keys and queries

For `Edm.TimeOfDay`, the generated schema enforces the hour, minute, second, and declared fractional precision. Omitted `Precision` means zero decimal places. Declare `Precision="12"` for picoseconds. The CSDL clock range ends at `23:59:59.999999999999`. Check older rows for seconds equal to `60` before migration. Ordinary time-of-day columns preserve the supplied spelling within the facet. [CSDL precision](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_Precision) · [CSDL primitive types](https://docs.oasis-open.org/odata/odata-csdl-xml/v4.01/os/odata-csdl-xml-v4.01-os.html#sec_PrimitiveTypes)

Bind keys and references using `TimeOfDay.to_sql_key(value)`. For example, `12:30` and `12:30:00.000` both encode as `12:30:00`. When importing an older recipe, check existing key rows for duplicates under that conversion and encode the matching foreign-key fields. For comparison of ordinary columns, call `register_temporal_operations(connection)` and use `ORDER BY Logged COLLATE ODATA_TIMEOFDAY` or `WHERE Logged = ? COLLATE ODATA_TIMEOFDAY`.
