import pytest
from megent.secrets.redact import Redactor

@pytest.mark.parametrize("raw,kind,gone", [
    ("key sk-ant-api03-" + "a" * 40, "anthropic", "sk-ant-api03"),
    ("sk-proj-" + "b" * 40, "openai", "sk-proj-"),
    ("AKIA" + "C" * 16, "aws", "AKIA"),
    ("AIza" + "d" * 35, "google", "AIza"),
    ("ghp_" + "e" * 36, "github", "ghp_"),
    ("xoxb-1234567890-abc", "slack", "xoxb-"),
    ("-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----", "private_key", "MIIE"),
    ("password = hunter2hunter2", "assignment", "hunter2hunter2"),
    ("授权码：abcdefgh12345678", "assignment", "abcdefgh12345678"),
])
def test_patterns_redacted(raw, kind, gone):
    r = Redactor().redact(raw)
    assert kind in r.hits
    assert gone not in r.text
    assert f"[已脱敏:{kind}]" in r.text

def test_assignment_keeps_label():
    assert Redactor().redact("password = hunter2hunter2").text == "password = [已脱敏:assignment]"

def test_short_values_untouched():
    r = Redactor().redact("password = short")
    assert r.text == "password = short" and r.hits == []

def test_known_values_redacted_exactly():
    r = Redactor(lambda: ["feishu-secret-123456", "short"]).redact("x feishu-secret-123456 y short")
    assert r.text == "x [已脱敏:known] y short"

def test_known_value_with_dot_is_redacted_whole():
    key = "sk-" + "a" * 22 + ".SuffixPart99"          # 前半截像 openai 的格式，后半截不像
    assert Redactor(lambda: [key]).redact(f"key {key} end").text == "key [已脱敏:known] end"

def test_known_password_with_spaces_is_redacted_whole():
    for pw in ("correcthorse batterystaple", "abcd efgh ijkl mnop"):   # 带空格的口令；Gmail 应用专用密码的样子
        assert Redactor(lambda: [pw]).redact(f"password: {pw}").text == "password: [已脱敏:known]"

def test_text_after_a_known_value_is_not_swallowed():
    key = "fs-secret-abcdefgh"
    assert Redactor(lambda: [key]).redact(f"url?api_key={key}&user=alice").text == "url?api_key=[已脱敏:known]&user=alice"

def test_nul_bytes_in_tool_output_are_left_alone():
    raw = "bin\x000\x00data token=abcdefghij"
    assert Redactor(lambda: ["zzzzzzzzzz"]).redact(raw).text == "bin\x000\x00data token=[已脱敏:assignment]"

def test_redact_obj_recurses():
    obj = {"a": ["sk-ant-api03-" + "a" * 40, 3], "b": {"c": "ok"}, "d": None}
    out = Redactor().redact_obj(obj)
    assert out["a"][0] == "[已脱敏:anthropic]" and out["a"][1] == 3 and out["b"] == {"c": "ok"} and out["d"] is None

def test_plain_chinese_untouched():
    text = "给王总的周报分点列，不超过一页"
    assert Redactor().redact(text).text == text

def test_redact_json_keeps_json_valid():
    import json
    raw = '{"command":"echo token=abcdefghijk","n":1}'
    assert Redactor().redact(raw).text.endswith("[已脱敏:assignment]")           # 按普通文字脱敏：结尾的 "} 也被吃掉了
    r = Redactor().redact_json(raw)
    assert json.loads(r.text) == {"command": "echo token=[已脱敏:assignment]", "n": 1} and r.hits == ["assignment"]
    assert Redactor().redact_json("not json token=abcdefghijk").text == "not json token=[已脱敏:assignment]"

def test_secret_as_dict_key_is_redacted_in_redact_obj():
    key = "sk-ant-api03-" + "k" * 40
    out = Redactor().redact_obj({key: 1, "ok": 2})
    assert out == {"[已脱敏:anthropic]": 1, "ok": 2}

def test_secret_as_dict_key_is_redacted_in_redact_json():
    import json
    key = "sk-ant-api03-" + "k" * 40
    r = Redactor().redact_json(json.dumps({key: {"n": 1}}))
    assert key not in r.text
    assert json.loads(r.text) == {"[已脱敏:anthropic]": {"n": 1}} and r.hits == ["anthropic"]

def test_colliding_redacted_keys_are_both_kept():
    k1, k2, k3 = ("sk-ant-api03-" + c * 40 for c in "abc")
    out = Redactor().redact_obj({k1: 1, k2: 2, k3: 3})
    assert out == {"[已脱敏:anthropic]": 1, "[已脱敏:anthropic] #2": 2, "[已脱敏:anthropic] #3": 3}

def test_key_hit_kinds_are_merged_into_hits():
    import json
    r = Redactor().redact_json(json.dumps({"AKIA" + "A" * 16: "token=abcdefghij"}))
    assert r.hits == ["aws", "assignment"]
