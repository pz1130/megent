import json
import re

import jsonschema
import pytest
from megent.prompts.templates import ALL_IDS, load

def test_all_templates_load_with_versions():
    assert set(ALL_IDS) == {"route", "extract", "relate", "said_vs_did", "copyme_ask", "sketch", "chapter", "review",
                            "overview", "exam_write", "exam_score", "exam_judge", "exam_questions", "task_summary",
                            "task_profile", "habit_observe", "habit_propose", "schedule_parse", "schedule_edit", "bg_judge",
                            "tidy_conflict", "tidy_same_meaning", "reflect", "skill_intro", "skill_export", "skill_privacy", "plugin_intro"}
    for tid in ALL_IDS:
        t = load(tid)
        # 阶段 2 的模板版本号按附录 G 写成连字符（task_summary → task-summary-2）
        assert t.id == tid and re.fullmatch(rf"(?:{tid}|{tid.replace('_', '-')})-\d+", t.version)
        assert t.system.strip() and t.user.strip()

def test_render_requires_every_value():
    t = load("extract")
    with pytest.raises(KeyError):
        t.render(items="x")
    s, u = t.render(items="[e1] 用户：……", related="（无）", mode="conversation", today="2026-11-12",
                    names="Alex Chen, Alex", who="用户")
    assert "[e1] 用户：……" in u and "$" not in u

def test_extract_template_states_purpose_and_examples():
    s, _ = load("extract").render(items="", related="", mode="conversation", today="2026-11-12", names="Alex",
                                  who="用户")
    for must in ("以后的活更像", "不再问", "不再犯", "一次性", "三段式", "周报", "王总"):
        assert must in s


def test_extract_example_matches_extraction_schemas():
    from megent.memory.extract import CANDIDATE_SCHEMA, EXTRACT_SCHEMA

    _, user = load("extract").render(items="", related="", mode="conversation", today="2026-11-12", names="Alex",
                                     who="用户")
    example = json.loads(re.search(r"```json\n(.*?)\n```", user, re.DOTALL).group(1))
    jsonschema.validate(example, EXTRACT_SCHEMA)
    for candidate in example["candidates"]:
        jsonschema.validate(candidate, CANDIDATE_SCHEMA)

def test_scorer_template_never_names_sides():
    s, u = load("exam_score").render(context="c", a="甲稿", b="乙稿", rubric="r")
    for word in ("Alex 写的", "原文", "它写的", "模型写的", "AI 写的"):
        assert word not in s + u
