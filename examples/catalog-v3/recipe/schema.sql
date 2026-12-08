-- Generated from OData metadata. Execute on an empty database.
-- Enable foreign_keys on every connection that writes data.
PRAGMA foreign_keys = ON;

BEGIN;

CREATE TABLE "Item" (
    "Id" INTEGER NOT NULL CHECK (
        "Id" BETWEEN -2147483648 AND 2147483647
    ),
    PRIMARY KEY ("Id")
) STRICT, WITHOUT ROWID;

CREATE TABLE "Purchase" (
    "Id" INTEGER NOT NULL CHECK (
        "Id" BETWEEN -2147483648 AND 2147483647
    ),
    "ItemId" INTEGER NOT NULL CHECK (
        "ItemId" BETWEEN -2147483648 AND 2147483647
    ),
    "Example.Archive_Id" INTEGER NOT NULL CHECK (
        "Example.Archive_Id" BETWEEN -2147483648 AND 2147483647
    ),
    PRIMARY KEY ("Id"),
    FOREIGN KEY ("ItemId") REFERENCES "Item" ("Id"),
    FOREIGN KEY ("Example.Archive_Id") REFERENCES "Purchase" ("Id"),
    UNIQUE ("Example.Archive_Id")
) STRICT, WITHOUT ROWID;

COMMIT;
