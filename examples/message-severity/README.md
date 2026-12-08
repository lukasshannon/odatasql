# Message severity

The `Messages` entity set uses `Values.MessageSeverity` from a fictional external schema. Run the following command from the repository root to resolve the vocabulary offline.

```sh
odatasql compile examples/message-severity/metadata.edmx --reference Severity.xml examples/message-severity/Severity.xml --out build/message-severity
```

Open `build/message-severity/schema.html` and expand **AllowedValues coverage**. The declared value list gives the vocabulary description for each severity. Its SQLite link leads to the constrained `Message.Severity` column.

In a new SQLite database, load and query the sample messages.

```sql
.read build/message-severity/schema.sql
.read examples/message-severity/rows.sql
SELECT Id, Severity FROM Message ORDER BY Id;
```

The four rows have severities `success`, `info`, `warning`, and `error`. An insert with `critical` fails the SQLite check constraint.
