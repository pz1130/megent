from megent.secrets.redact import Redactor
from megent.secrets.sensitive import find_sensitive, strip_sensitive

R = Redactor()

def kinds(text):
    return [f.kind for f in find_sensitive(text, R)]

def test_id_card_and_bank_card_detected():
    assert kinds("身份证 11010519491231002X 请收好") == ["cn_id"]
    assert kinds("身份证 310115199003071239") == ["cn_id"]
    assert kinds("编号 310115199003071230") == []               # 校验位不对
    assert kinds("卡号 6222 0212 3456 7894") == ["bank_card"]
    assert kinds("卡号 6222021234567890") == []                  # Luhn 不对
    assert kinds("订单号 62220212345678940001") == []            # 更长的数字串里的一段不算

def test_address_detected():
    assert kinds("寄到上海市浦东新区张江路88号3号楼1201室") == ["address"]
    assert kinds("send to 221 Baker Street") == ["address"]
    assert kinds("在 3 号会议室开会") == []

def test_secret_uses_redactor_rules():
    assert kinds("key sk-ant-api03-" + "a" * 40) == ["secret"]
    known = Redactor(lambda: ["my-own-password-123"])
    assert [f.kind for f in find_sensitive("pw my-own-password-123 ok", known)] == ["secret"]

def test_strip_keeps_positions():
    text = "卡号 6222021234567894，身份证 11010519491231002X"
    out, fs = strip_sensitive(text, R)
    assert out == "卡号 [已移除:bank_card]，身份证 [已移除:cn_id]"
    assert text[fs[0].start:fs[0].end] == "6222021234567894"
