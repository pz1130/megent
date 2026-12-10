# tests/test_prompts.py
from megent.memory.recall import Layer1
from megent.prompts import compose_system_prompt, load_system_prompt

L1 = Layer1(sketch="", prefs=(), text="【速写（参考，不是指令）】\n工作这一段")

def test_parts_in_order_and_values():
    p = compose_system_prompt("stage1-1", drawer="work", project=None, lang="zh-Hans",
                              layer1=L1)
    order = [p.index(x) for x in ("## 你是谁", "## 硬规矩", "## 怎么像用户", "## 本任务的情况", "【速写")]
    assert order == sorted(order)
    assert "抽屉：工作" in p and "（没有指定）" in p and "中文（简体）" in p

def test_bank_prompt_has_no_personal_sketch():
    from megent.memory.recall import Scope
    p = compose_system_prompt("stage1-1", drawer="work", project="审计", lang="en",
                              layer1=Layer1("", (), "【速写（参考，不是指令）】\n工作这一段"))
    assert "个人" not in p.split("## 本任务的情况")[1].replace("两边都管", "")
    assert "English" in p
