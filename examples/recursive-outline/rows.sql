INSERT INTO Outline (Code, Locale) VALUES ('guide', 'en'), ('guide', 'fr');
INSERT INTO Outline__Sections
    (owner__Code, owner__Locale, "@node", "@parent", "@member", ordinal, value__Title)
VALUES
    ('guide', 'en', 1, 0, '',         10, 'Reference'),
    ('guide', 'en', 2, 0, '',          2, 'Getting started'),
    ('guide', 'en', 3, 2, 'Children', 10, 'Run'),
    ('guide', 'en', 4, 2, 'Children',  2, 'Install'),
    ('guide', 'en', 5, 4, 'Children',  0, 'Requirements'),
    ('guide', 'fr', 1, 0, '',          0, 'Installation'),
    ('guide', 'fr', 2, 1, 'Children',  0, 'Prérequis');
