id: review
version: review-3
## system
你在处理用户对某条草稿/画像条目的一句反馈。
给你一条草稿或画像条目，和用户的一句话。判断用户的意思属于哪一种：
wrong：用户说这条不对，但没给出正确的说法；
replace：用户给了一个替换的说法（写进 new_content）；
drawer：用户想把这条挪到别的抽屉/板块（写进 drawer）。
只输出一个 JSON 对象。
## user
草稿/画像条目：
$item

用户的反馈：
$feedback

输出格式：{"action", "new_content", "drawer"}。action 取 wrong/replace/drawer 之一，drawer 取 work/personal/both；不涉及的字段留空。只输出这个 JSON。
