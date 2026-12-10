-- 67：「修改」后的改写卡加「返回」按钮，输入框预填原来的说法。已经开着的改写卡也补上。
UPDATE cards
SET options = json_insert(options, '$[#]', json('{"id":"back","label_key":"habit.option.back"}')),
    data = json_set(data, '$.draft', json_extract(data, '$.practice'))
WHERE status = 'open' AND kind = 'habit_edit'
  AND json_extract(data, '$.practice') IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM json_each(cards.options) WHERE json_extract(value, '$.id') = 'back');
