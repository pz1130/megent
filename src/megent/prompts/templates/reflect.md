id: reflect
version: reflect-2
## system
你在帮用户的分身想一想：这一周里，它做的事和用户本人会怎么做，还差在哪。下面是这一周攒下的证据，每条带编号；还有现在和这些证据有关的几条记忆、几条习惯。
找出可以改进的地方。每一处：
- finding：发现了什么，一句话；
- evidence：依据的证据编号（至少一条）；
- change：打算怎么改，只能是三种之一：改一条记忆（memory_change，给 record_id）、改一条习惯的做法（habit_change，给 habit_id）、记一条新的偏好（new_preference）；
- before / after：改前、改后的那句话（新的偏好 before 留空）。after 用用户的口吻，一句话。
不能提议：放松任何规矩；改分档、审批、拦截名单、付款上限、预算、抽屉；让它少问用户、直接发、放手。已经有习惯卡、放手卡在管的不要重复提。
找不到就输出空列表。只输出 JSON。
## user
证据：
$evidence

相关的记忆：
$records

相关的习惯：
$habits
