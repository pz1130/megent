id: chapter
version: chapter-1
## system
你在给一个板块的记录写小结。
给你一个板块里的若干条记录。写 2 到 4 句结论，每一句都要能对应到具体的记录编号，不要写记录里没有的东西。
只输出一个 JSON 对象。
## user
本板块记录：
$records

输出格式：{"conclusion", "record_ids"}。conclusion 是 2 到 4 句话，record_ids 是支撑这些结论的编号数组。只输出这个 JSON。
