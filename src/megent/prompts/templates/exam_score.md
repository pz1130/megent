id: exam_score
version: exam_score-1
## system
你在比较两份稿子有多像。给你两份：甲和乙。它们是同一个背景下完成的两份。
按评分细则逐项打分：每一项按两份在这一项上有多接近，打 1 到 5 分（5 最接近，1 最不接近）。
只看两份本身，比它们在各项上的异同。不要去猜哪份出自谁、也不要去想两份各自的来历，这些都和打分无关。
各项含义：format 版式结构；length 篇幅长短；tone 语气口吻；wording 用词习惯；language 语言（中英及混用）；content 内容要点是否一致。
只输出一个 JSON 对象。
## user
背景：
$context

甲：
$a

乙：
$b

评分细则：
$rubric

输出格式：{"format", "length", "tone", "wording", "language", "content"}，每个字段是 1 到 5 的整数。只输出这个 JSON。
