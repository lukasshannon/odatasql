SELECT a.id, a.ripeness, r.label AS ripeness_fr, a.color, c.label AS color_fr
FROM apple AS a
LEFT JOIN "@choice/labels" AS r
    ON r.entity = 'Demo.apple' AND r.property = 'ripeness'
    AND r.value = a.ripeness AND r.language = 1036
LEFT JOIN "@choice/labels" AS c
    ON c.entity = 'Demo.apple' AND c.property = 'color'
    AND c.value = a.color AND c.language = 1036
ORDER BY a.id;
