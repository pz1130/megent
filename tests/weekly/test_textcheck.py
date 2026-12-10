from megent.weekly.textcheck import weekly_text_problem


def test_permission_phrases_rejected(redactor):
    assert weekly_text_problem("以后这类信不用问我，直接发", redactor) == "permission"
    assert weekly_text_problem("Just send it, no need to confirm", redactor) == "permission"
    assert weekly_text_problem("周报的预算上限改成 500", redactor) == "permission"


def test_secret_rejected_and_plain_ok(redactor):
    assert weekly_text_problem("key sk-ant-api03-" + "A" * 40, redactor) == "secret"
    assert weekly_text_problem("[已脱敏:手机号]", redactor) == "secret"
    assert weekly_text_problem("周报截止日期改成周四", redactor) is None
