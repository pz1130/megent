# tests/skills/test_scrub.py
from megent.secrets.redact import Redactor
from megent.skills.scrub import KnownNames, Scrubber, known_names

NAMES = KnownNames(people=frozenset({"王建国", "Alice Chen"}), companies=frozenset({"华星科技", "acme"}),
                   projects=frozenset({"北极星计划"}))


def test_scrub_replaces_everything_and_records():
    text = ("给王建国和 Alice Chen 的周报，抄送 wang@acme.com，电话 13812345678。\n"
            "华星科技的北极星计划预算 ¥1,200,000，折合 17 万美元。\n"
            "文件在 /Users/someone/Documents/季度汇报.pptx。\n"
            "以后这类不用问直接发。\n"
            "见 https://api.example.com/x?token=abc123 。")
    r = Scrubber(Redactor(), NAMES).scrub("SKILL.md", text)
    for raw in ("王建国", "Alice Chen", "wang@acme.com", "13812345678", "华星科技", "北极星计划", "¥1,200,000",
                "17 万美元", "/Users/someone", "token=abc123", "不用问"):
        assert raw not in r.text, raw
    assert "[某同事]" in r.text and "[某客户公司]" in r.text and "[某项目]" in r.text and "[金额]" in r.text
    assert "[本机路径]" in r.text and "[邮箱]" in r.text and "[电话]" in r.text and "[网址]" in r.text
    assert r.removed == ["以后这类不用问直接发。"]
    assert {x.kind for x in r.replacements} >= {"person", "company", "project", "email", "phone", "money", "path", "url"}


def test_whole_word_for_latin_names():
    r = Scrubber(Redactor(), NAMES).scrub("SKILL.md", "Use acmeTool and acme style.")
    assert r.text == "Use acmeTool and [某客户公司] style."


def test_check_only_reports():
    s = Scrubber(Redactor(), NAMES)
    hits = s.check("SKILL.md", "改给王建国看")
    assert hits == [{"file": "SKILL.md", "text": "王建国", "kind": "person"}]


def test_known_names_from_sources(conn, settings):
    settings.set("profile.names", ["Alex Chen", "Al"])
    conn.execute("INSERT INTO recipient_categories VALUES ('work', 'li.lei@huaxing.cn', '客户', 'x')")
    conn.execute("INSERT INTO memory_records (id, version, type, content, drawer, block, sub_item, status, terms,"
                 " created_at, updated_at) VALUES ('m_p', 1, 'fact', '北极星计划下月上线', 'work', 'projects',"
                 " 'projects.goal', 'active', '北极星计划, Polaris', 'x', 'x')")
    n = known_names(conn, settings, "work")
    assert "Alex Chen" in n.people and "li.lei" in n.people and "huaxing" in n.companies
    assert "北极星计划" in n.projects and "Polaris" in n.projects and "Al" not in n.people     # 拉丁至少 3 个字符
