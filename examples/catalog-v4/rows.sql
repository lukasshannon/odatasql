BEGIN;
INSERT INTO Record (Id) VALUES ('book');
INSERT INTO Item (Id, Amount, Details__present, Details__Label) VALUES ('book', '4.250', 1, 'Paperback');
INSERT INTO Item__Tags (owner__Id, ordinal, value) VALUES ('book', 0, 'fiction');
INSERT INTO Purchase ("@set", Id, ItemId) VALUES ('Example.Service/Purchases', 10, 'book');
INSERT INTO "@singleton/Example.Service/CurrentPurchase" ("target_@set", target_Id) VALUES ('Example.Service/Purchases', 10);
INSERT INTO Comment (Id, "Other.Comment.Purchase_@set", "Other.Comment.Purchase_Id") VALUES (1, 'Example.Service/Purchases', 10);
COMMIT;
