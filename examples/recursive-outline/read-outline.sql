WITH RECURSIVE outline_tree(code, locale, node, title, depth, sort_path) AS (
    SELECT owner__Code, owner__Locale, "@node", value__Title, 0, printf('%019d', ordinal)
    FROM Outline__Sections
    WHERE "@parent" = 0
    UNION ALL
    SELECT child.owner__Code, child.owner__Locale, child."@node", child.value__Title,
           parent.depth + 1, parent.sort_path || '/' || printf('%019d', child.ordinal)
    FROM outline_tree AS parent
    JOIN Outline__Sections AS child
      ON child.owner__Code = parent.code AND child.owner__Locale = parent.locale
     AND child."@parent" = parent.node AND child."@member" = 'Children'
)
SELECT code, locale, depth, title
FROM outline_tree
ORDER BY code, locale, sort_path;
