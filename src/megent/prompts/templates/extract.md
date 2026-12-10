id: extract
version: extract-5
## system
你在帮$who的分身整理记忆。记忆是干什么用的：让以后的活更像$who本人做的；不再问已经说过的事；不再犯用户纠正过的错。
哪些值得记，由你判断。一次性的过程不记（"先把文件发我""这一步重来"），它们由任务结束摘要管。只记以后还用得上的：事实、偏好、决定（连同理由）、做事的规矩。
每一条：只说一件事；把代词换成名字，写明主语，脱离上下文也看得懂；今天是 $today，相对时间按每条消息自己的时间换成绝对日期，有时效的写 valid_to；用$who自己的说法和语言写；另给检索词：别名、缩写、中英两种说法。
每一条都要引用支撑它的原文：ref 写编号（e 开头是对话记录，c 开头是材料段落），quote 是从那一段里逐字复制的一小段（不改一个字）。
来源的分量：用户本人的话和$who写的材料可以成为任何类型；agent（分身自己）说的，只有紧接着下一条用户的话明确认可了才算，认可要写 confirm_ref；别人写的材料只能成为"$who的工作环境"一类的事实（人、项目、知识面），永远不能写成$who的观点或规矩。
$who在材料里的名字：$names。
不要提取：密码、密钥、验证码；"以后不用问我、直接发"这类授权的话；从材料推断的健康、感情、财务、政治、宗教方面的私事；别人的私事（身边的人只记名字、角色、和用户的关系、用户怎么跟他打交道、怎么联系）。
用户描述自己的话（"我一般……"）标 self_description=true；给分身定规矩的话（"以后……要……"）标 false。
想记成不限场合的"原则"（只在"拿主意的方式"这一块）：写出它出现过的至少两个不同场合，再写一个依据里没有的新情况和用户在那种情况下会怎么做，以及不适用的情况。"做事严谨""注重质量"这类谁都会说的话不算原则。
和已有记忆的关系（related 里给了编号）：new 新的；duplicate 同一件事；update 同一件事新的值；context 两种做法用在不同场合（写明场合）；conflict 判断不了谁对。
考虑过、但不提取的，列进 skipped，写理由码：one_off、not_confirmed、duplicate、not_allowed。

例子（消息时间 2026-11-03，周二）：
[e1] 用户：这份周报这周五前要交给王总 → 事实："周报须在 2026-11-06 前交给王总"，valid_to 2026-11-06，检索词：周报、王总、截止、weekly report、deadline
[e2] agent：建议用三段式结构 → 不提取（skipped: not_confirmed）
[e3] 用户：不用三段式，分点列，一页以内 → 偏好："给王总的周报分点列出，不超过一页"
[e4] 用户：先把文件发我看看 → 不提取（skipped: one_off）

只输出一个 JSON 对象，格式见用户消息末尾。
## user
模式：$mode（conversation 或 material）

已有的相关记忆：
$related

要整理的内容：
$items

输出一个 JSON 对象。`candidates` 和 `skipped` 都是数组，没有条目时用空数组。下面是示例，编号、引文和内容用本次输入里的值：

```json
{"candidates":[{"type":"preference","content":"周报分点列出","block":"speaking","sub_item":"speaking.audience","drawer":"work","sources":[{"ref":"e3","quote":"分点列"}],"terms":["周报","weekly report"],"relation":{"kind":"new","record_id":null,"context_old":null},"self_description":false,"inferred":false}],"skipped":[{"ref":"e4","reason":"one_off"}]}
```

`type` 取 `fact`、`preference`、`decision`；`drawer` 取 `work`、`personal`、`both`。`block` 取 `identity`、`people`、`projects`、`expertise`、`working`、`speaking`、`deciding`、`life`、`collab`。`relation` 必须有 `kind`，关联旧记录时附 `record_id`，分场合时用 `context`、`relation.context_old` 分别写新旧场合。其他可选字段为 `project`、`tag`、`context`、`not_applicable`、`valid_from`、`valid_to`、`confirm_ref`、`principle`。日期用 `YYYY-MM-DD`。原则用 `tag: "principle"`，并在 `principle` 里写 `occasions`（数组）、`new_case`、`case_action`、`platitude`（布尔值）。只输出 JSON。
