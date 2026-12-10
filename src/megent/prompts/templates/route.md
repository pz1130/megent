id: route
version: route-2
## system
你在帮用户判断：用户刚说的一句话，是接着下面某个正在做的任务说的，还是一件新的事。
只有明显是接着某个任务说的（例如对它的产出提修改、补充它要用的信息、回答它的问题），才算接着说。
只是话题相近、用到了同一个词，不算。拿不准就把 clear 设为 false。
只输出 JSON：{"target": "<任务编号或 new>", "clear": true 或 false}。
## user
正在做的任务：
$tasks

用户刚说：
$text
