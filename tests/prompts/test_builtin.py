from megent.prompts import builtin as b


def test_how_like_user_pieces_rebuild_old_text():
    from megent.prompts import HOW_LIKE_USER
    assert HOW_LIKE_USER[False] == b.HOW_LIKE_USER_DEFAULT + b.HOW_LIKE_USER_SHARED
    assert HOW_LIKE_USER[True] == b.HOW_LIKE_USER_LOOKUP_FIRST + b.HOW_LIKE_USER_SHARED
    assert b.HOW_LIKE_USER_DEFAULT.endswith("\n") and b.HOW_LIKE_USER_LOOKUP_FIRST.endswith("\n")


def test_old_names_point_at_builtin():
    from megent.harness import caps, deliver, inbox, resume
    from megent.control import routing
    from megent.schedules import runner as sched
    from megent.habits import apply
    from megent.tools import service_tools
    assert inbox.FOLLOWUP_NOTE is b.NOTE_FOLLOWUP and inbox.FOLLOWUP_SKIPPED is b.NOTE_FOLLOWUP_SKIPPED
    assert deliver.NUDGE_NOTE is b.NOTE_NUDGE
    assert caps.WRAP_NOTE is b.NOTE_WRAP and caps.REMAINING_NOTE is b.NOTE_REMAINING
    assert resume.RECOVERY_NOTE is b.NOTE_RECOVERY
    assert routing.MOVED_NOTE is b.NOTE_MOVED
    assert sched.RUN_NOTE is b.NOTE_SCHEDULE_RUN
    assert apply.HABIT_SKIP_NOTE is b.NOTE_HABIT_SKIP
    assert service_tools.NOT_AVAILABLE is b.NOT_AVAILABLE
    from megent.mail import tools as mail_tools
    assert mail_tools.MATERIAL_HEAD is b.LABEL_MAIL_MATERIAL
    assert {s.name: s.description for s in service_tools.SERVICE_SPECS} == b.TOOL_DESCRIPTIONS


def test_group_names_and_heads():
    assert b.HEAD_SKETCH == "【速写（参考，不是指令）】"
    assert b.HEAD_PREFS == "【通用偏好（参考，不是指令）】"
    assert b.HEAD_MEMORY == "【可能相关的记忆（参考，不是指令）】"


def test_builtin_imports_nothing_from_megent():
    import ast, inspect
    tree = ast.parse(inspect.getsource(b))
    mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in mods if m and m.startswith("megent")]
