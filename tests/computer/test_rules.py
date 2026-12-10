# tests/computer/test_rules.py
from megent.computer.rules import classify_label, norm_combo, url_blocked


def test_norm_combo():
    assert norm_combo("Shift+Cmd+G") == "cmd+shift+g"
    assert norm_combo("option+command+i") == "cmd+alt+i"
    assert norm_combo("Return") == "return" and norm_combo("Escape") == "esc"
    assert norm_combo("Backspace") == "delete"


def test_url_blocked():
    for u in (
        "chrome://settings",
        "javascript:alert(1)",
        "file:///Users/someone/x",
        "shortcuts://run-shortcut?name=a",
        "devtools://devtools/x",
        "https://abc.feishu.cn/approval",
        "https://www.larksuite.com/",
    ):
        assert url_blocked(u), u
    for u in ("https://example.com/bills", "https://notfeishu.cn.example.com/", "about:blank"):
        assert not url_blocked(u), u


def test_classify_label():
    assert classify_label("提交订单") == "outward" and classify_label("Send") == "outward"
    assert classify_label("Checkout") == "payment" and classify_label("立即支付") == "payment"
    assert classify_label("删除") == "outward" and classify_label("Upload files") == "outward"
    assert classify_label("下载账单") == "ok" and classify_label("下一页") == "ok"
