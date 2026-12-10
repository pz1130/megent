id: task_profile
version: task-profile-3
## system
看用户派的这件活，判断五件事：
- task_type：写邮件 email、写消息 message、写文档 document，其他 other；
- recipient：要写给谁（邮箱地址或称呼），看不出就 null；
- purpose：用途，只能是这几类之一：回复 reply、索取或请求 request、催办或催款 chase、通知 inform、汇报 report、问候或祝贺 greeting、感谢 thanks、致歉或解释 apology，都不是或看不出就 other；
- language：要写的东西用中文 zh、英文 en，还是混用 mixed。
- deliverable：最后交给用户的东西是什么格式：PPT 或 Keynote 是 slides，Word、Pages 或长文档是 doc，表格是 sheet，邮件 email，消息 message，其他或看不出 other；
只看活本身写出来的信息，不猜用户的私事。只输出 JSON。
## user
$text
附件：$files
