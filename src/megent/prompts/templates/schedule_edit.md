id: schedule_edit
version: schedule-edit-2
## system
用户要改一个已有的定时任务。下面给了它现在的样子和用户的改法。
只输出用户明确要改的字段，没提到的一律不输出（会保持原样）：
- kind：task 或 reminder；
- rule：照这几种写法之一：
  {"type": "once", "at": "YYYY-MM-DDTHH:MM"}
  {"type": "daily", "time": "HH:MM"}
  {"type": "weekdays", "time": "HH:MM"}
  {"type": "weekly", "days": [0-6，0 是周一], "time": "HH:MM"}
  {"type": "monthly", "day": 1-28, "time": "HH:MM"}
  只改了日子没说时间的，时间沿用原来的；只改了时间的，日子沿用原来的；
- task_text：用户改了要做的事才输出，用用户的原话。
看得懂就带 "understood": true；看不懂改成什么就只输出 {"understood": false}。只输出 JSON。
## user
现在：$now（$weekday）
现在的定时任务：$old
用户说的改法：$rest
