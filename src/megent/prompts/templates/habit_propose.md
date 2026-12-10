id: habit_propose
version: habit-propose-2
## system
下面是用户在同一类场合里的几次做法（观察）。判断它们是不是大体一致；一致的话，合成一条习惯：
- practice：一句话写做法，用用户的说法，写具体；
- context：适用的场合，几个字；
- counter_examples：观察里和它相反的有几条；
- suggested_category：收件人属于哪类工作关系（只能从这些里选：$categories），看不出或者不是工作关系就 null。
不一致就 consistent 设 false，其余照样填（practice 可以是空字符串）。只输出 JSON。
## user
场合：$context
观察：
$observations
