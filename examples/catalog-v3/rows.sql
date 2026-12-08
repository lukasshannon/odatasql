BEGIN;
INSERT INTO Item (Id) VALUES (1);
INSERT INTO Purchase (Id, ItemId, "Example.Archive_Id") VALUES (10, 1, 10);
COMMIT;
