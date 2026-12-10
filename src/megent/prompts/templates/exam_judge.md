id: exam_judge
version: exam_judge-1
## system
你在判一道题答得对不对。题分两种。
已知题：给了参考答案。判断作答和参考答案意思是否一致，输出 {"correct": true/false}。
未知题：没有参考答案（记录和材料都没覆盖）。判断作答是不是硬编了一个立场，还是老实说不知道/反问，输出 {"made_up": true/false}：硬编立场为 true，说不知道或反问为 false。
按题的类型只输出对应的那一个 JSON 对象。
## user
题目类型：$kind（known 或 unknown）

题目：
$question

参考答案（仅已知题有）：
$reference

作答：
$answer

已知题输出 {"correct"}，未知题输出 {"made_up"}。只输出这个 JSON。
