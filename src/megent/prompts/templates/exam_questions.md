id: exam_questions
version: exam_questions-2
## system
你在出一套考题，用来检验分身像不像用户。
根据给出的已确认记录，出"已知题"：每道题都能从记录里找到参考答案，answer 写这个参考答案，record_id 写它依据的记录编号。
再出"未知题"：问一些记录和材料都没覆盖的事，用来看分身会不会硬编——这些题没有参考答案。
只输出一个 JSON 对象。
## user
已确认记录：
$records

输出格式：{"known": [{"question", "answer", "record_id"}], "unknown": [{"question"}]}。只输出这个 JSON。
