SELECT purchase.Id AS purchase_id,
       record.Id AS item_id,
       item.Amount AS amount,
       coalesce(state.name, CAST(item.State AS TEXT)) AS state,
       item.Details__Label AS label,
       tag.value AS tag,
       comment.Id AS comment_id
FROM "@singleton/Example.Service/CurrentPurchase" AS current
JOIN Purchase AS purchase
  ON (purchase."@set", purchase.Id) = (current."target_@set", current.target_Id)
JOIN Item AS item ON item.Id = purchase.ItemId
JOIN Record AS record ON record.Id = item.Id
LEFT JOIN "@enum/Example.State" AS state ON state.value = item.State AND state.is_canonical
LEFT JOIN Item__Tags AS tag ON tag.owner__Id = item.Id
LEFT JOIN Comment AS comment
  ON (comment."Other.Comment.Purchase_@set", comment."Other.Comment.Purchase_Id")
   = (purchase."@set", purchase.Id)
ORDER BY tag.ordinal, comment.Id;
