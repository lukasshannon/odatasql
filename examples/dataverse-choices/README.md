# Dataverse Choice labels

This simulated Dataverse capture defines two integer Choice columns and a multi-select `uses` column on an apple. Code 2 means “Ripe <ready>” for ripeness and “Red” for color. Each has a French translation. Ripeness code 7 has no supplied label.

From the repository root, compile the capture offline and open the generated `build/apples/schema.html` to see the values and translations beside each column.

```shell
odatasql compile examples/dataverse-choices/capture --out build/apples
sqlite3 build/apples/example.db
```

In a new SQLite database, run the following commands to load three apples and query their French labels. The query keeps the numeric codes visible even when a translation is missing.

```text
.read build/apples/schema.sql
.read examples/dataverse-choices/rows.sql
.headers on
.read examples/dataverse-choices/labels.sql
```

To query the multi-select column, run `.parameter set :language 1036` in the same SQLite session. In the HTML report, expand **Query selected labels in SQLite** beside `uses` and paste its query into SQLite. For apple 1, code 1 has the French label “Tarte”, code 11 has only the English label “Juice”, and code 9 is absent from the captured choices. All three appear in `selected_code`. For code 11, `captured_code` is 11 and the French label is NULL. For code 9, both `captured_code` and the label are NULL. Set the language to 1033 and rerun the query to see the English labels.
