-- Generated from OData metadata. Execute on an empty database.
-- Enable foreign_keys on every connection that writes data.
PRAGMA foreign_keys = ON;

BEGIN;

CREATE TABLE "Record" (
    "Id" TEXT NOT NULL CHECK (
        (CASE WHEN instr("Id", char(0)) THEN instr(replace("Id", char(1), ' ') || char(1), char(1)) - 1 ELSE length("Id") END) <= 40
    ),
    PRIMARY KEY ("Id"),
    FOREIGN KEY ("Id") REFERENCES "Item" ("Id") DEFERRABLE INITIALLY DEFERRED
) STRICT, WITHOUT ROWID;

CREATE TABLE "Item" (
    "Id" TEXT NOT NULL CHECK (
        (CASE WHEN instr("Id", char(0)) THEN instr(replace("Id", char(1), ' ') || char(1), char(1)) - 1 ELSE length("Id") END) <= 40
    ),
    "Amount" TEXT CHECK (
        "Amount" NOT GLOB '--*' AND
        instr("Amount",char(0))=0 AND
        length(replace(ltrim("Amount",'-'),'.','')) > 0 AND
        replace(ltrim("Amount",'-'),'.','') NOT GLOB '*[^0-9]*' AND
        instr(ltrim("Amount",'-'),'.') != 1 AND
        substr(ltrim("Amount",'-'),-1) != '.' AND
        length(ltrim("Amount",'-')) - length(replace(ltrim("Amount",'-'),'.','')) <= 1 AND
        (CASE WHEN instr(ltrim("Amount",'-'),'.')=0 THEN 0 ELSE length(ltrim("Amount",'-'))-instr(ltrim("Amount",'-'),'.') END) <= 3 AND
        length(ltrim(substr(ltrim("Amount",'-'),1,instr(ltrim("Amount",'-')||'.','.')-1),'0')) + (CASE WHEN instr(ltrim("Amount",'-'),'.')=0 THEN 0 ELSE length(ltrim("Amount",'-'))-instr(ltrim("Amount",'-'),'.') END) <= 12 AND
        length(ltrim(substr(ltrim("Amount",'-'),1,instr(ltrim("Amount",'-')||'.','.')-1),'0')) <= 9
    ),
    "State" INTEGER NOT NULL DEFAULT 1 CHECK (
        "State" BETWEEN -2147483648 AND 2147483647
    ),
    "Details__present" INTEGER NOT NULL DEFAULT 0 CHECK (
        "Details__present" BETWEEN 0 AND 1
    ),
    "Details__Label" TEXT,
    PRIMARY KEY ("Id"),
    FOREIGN KEY ("Id") REFERENCES "Record" ("Id") ON DELETE CASCADE,
    CHECK ("Details__present" = 1 OR "Details__Label" IS NULL)
) STRICT, WITHOUT ROWID;

CREATE TABLE "Purchase" (
    "Id" INTEGER NOT NULL CHECK (
        "Id" BETWEEN -2147483648 AND 2147483647
    ),
    "ItemId" TEXT NOT NULL,
    "@set" TEXT NOT NULL,
    PRIMARY KEY ("@set", "Id"),
    CHECK (length("@set") > 0),
    CHECK ("@set" NOT IN ('Example.Service/Items')),
    FOREIGN KEY ("ItemId") REFERENCES "Item" ("Id")
) STRICT, WITHOUT ROWID;

CREATE TABLE "Comment" (
    "Id" INTEGER NOT NULL CHECK (
        "Id" BETWEEN -2147483648 AND 2147483647
    ),
    "Other.Comment.Purchase_@set" TEXT,
    "Other.Comment.Purchase_Id" INTEGER CHECK (
        "Other.Comment.Purchase_Id" BETWEEN -2147483648 AND 2147483647
    ),
    PRIMARY KEY ("Id"),
    CHECK (("Other.Comment.Purchase_@set" IS NOT NULL) = ("Other.Comment.Purchase_Id" IS NOT NULL)),
    FOREIGN KEY ("Other.Comment.Purchase_@set", "Other.Comment.Purchase_Id") REFERENCES "Purchase" ("@set", "Id")
) STRICT, WITHOUT ROWID;

CREATE TABLE "Item__Tags" (
    "owner__Id" TEXT NOT NULL CHECK (
        (CASE WHEN instr("owner__Id", char(0)) THEN instr(replace("owner__Id", char(1), ' ') || char(1), char(1)) - 1 ELSE length("owner__Id") END) <= 40
    ),
    "ordinal" INTEGER NOT NULL CHECK (
        "ordinal" BETWEEN -9223372036854775808 AND 9223372036854775807
    ),
    "value" TEXT NOT NULL,
    PRIMARY KEY ("owner__Id", "ordinal"),
    FOREIGN KEY ("owner__Id") REFERENCES "Item" ("Id") ON DELETE CASCADE,
    CHECK ("ordinal" >= 0)
) STRICT, WITHOUT ROWID;

CREATE TABLE "@singleton/Example.Service/CurrentPurchase" (
    "@slot" INTEGER NOT NULL DEFAULT 1 CHECK (
        "@slot" BETWEEN -2147483648 AND 2147483647
    ),
    "target_@set" TEXT NOT NULL,
    "target_Id" INTEGER NOT NULL CHECK (
        "target_Id" BETWEEN -2147483648 AND 2147483647
    ),
    PRIMARY KEY ("@slot"),
    CHECK ("@slot" = 1),
    FOREIGN KEY ("target_@set", "target_Id") REFERENCES "Purchase" ("@set", "Id")
) STRICT, WITHOUT ROWID;

CREATE VIEW "@enum/Example.State" (ordinal, name, value, is_canonical) AS
VALUES
    (0, 'Open', 1, 1),
    (1, 'Closed', 2, 1);

COMMIT;
