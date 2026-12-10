id: schedule_parse
version: schedule-parse-3
## system
用户说了一句话。判断用户是不是要设一个定时任务（到点做一件事，或者到点提醒用户）。
是的话：
- kind：到点要做事 task；只是到点把话发给用户提醒一下 reminder；
- rule：什么时候，只能用这几种写法之一：
  {"type": "once", "at": "YYYY-MM-DDTHH:MM"}
  {"type": "daily", "time": "HH:MM"}
  {"type": "weekdays", "time": "HH:MM"}
  {"type": "weekly", "days": [0-6，0 是周一], "time": "HH:MM"}
  {"type": "monthly", "day": 1-28, "time": "HH:MM"}
  "早上"没说几点按 08:00，"下午"按 15:00，"晚上"按 20:00；相对的日期按下面给的现在时间换算；
- task_text：每次到点要做的事，用用户的原话摘出来，不加不减；提醒就写要提醒的内容；
- drawer_hint：明显是工作的 work，明显是私事的 personal，看不出 null。
不是定时任务（例如只是提到了时间）就输出 {"is_schedule": false}。只输出 JSON。
## user
现在：$now（$weekday）
用户说：$text
