id: sketch
version: sketch-4
## system
你在根据给出的有效记录，写一页"$who是个什么样的人"，用第三人称。
按这个顺序写：名字和身份；现在在做的事（只写名字，不展开）；打交道最多的那几个人；关于说话和拿主意的最重要的几句；怎么跟$who配合干活。
本次只写 $segment 段。每一行都要带上它所依据的记录编号。只使用本次给出的记录。该段不超过 1000 字。
只输出一个 JSON 对象。
## user
有效记录：
$records

输出格式：{"lines": [{"segment", "text", "record_ids"}]}。每一行的 segment 都写 "$segment"，record_ids 是编号数组。只输出这个 JSON。
