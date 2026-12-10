import pytest
from megent.prompts import CURRENT_TASK_PROMPT, catalog
from megent.prompts.book import BadParts, PromptBook, SaveConflict


@pytest.fixture
def book(conn, settings):
    return PromptBook(conn, settings, clock=lambda: 1_800_000_000.0)


def route_parts(**change):
    p = catalog.default_parts("bg.route")
    p.update(change)
    return p


def test_fresh_book_is_all_defaults(book):
    assert book.template("route").version == "route-2"
    assert book.candidate() == CURRENT_TASK_PROMPT
    assert book.latest_set() == book.current_set() == CURRENT_TASK_PROMPT
    assert book.task_text("task.how_like_user.shared", CURRENT_TASK_PROMPT) == catalog.default_parts("task.how_like_user.shared")["text"]
    assert [v.is_default for v in book.history("bg.route")] == [True]


def test_bg_save_is_live_and_versioned(book):
    p = route_parts(system=catalog.default_parts("bg.route")["system"] + "\n多一句。")
    v = book.save("bg.route", p, "route-2")
    assert v == "route-2.u1"
    t = book.template("route")
    assert t.version == "route-2.u1" and t.system.endswith("多一句。")
    assert book.save("bg.route", p, "route-2.u1") == "route-2.u2"
    assert [x.version for x in book.history("bg.route")] == ["route-2.u2", "route-2.u1", "route-2"]


def test_save_conflict_on_stale_base(book):
    book.save("bg.route", route_parts(), "route-2")
    with pytest.raises(SaveConflict):
        book.save("bg.route", route_parts(), "route-2")


def test_bad_parts_rejected_and_nothing_stored(book, conn):
    with pytest.raises(BadParts) as e:
        book.save("bg.route", route_parts(user="没有占位符"), "route-2")
    assert e.value.errors[0].part == "user"
    assert conn.execute("SELECT count(*) FROM prompt_texts").fetchone()[0] == 0


def test_use_old_and_default(book):
    book.save("bg.route", route_parts(), "route-2")
    book.save("bg.route", route_parts(), "route-2.u1")
    assert book.use("bg.route", "route-2.u1") == "route-2.u1"
    assert book.template("route").version == "route-2.u1"
    book.use("bg.route", "default")
    assert book.template("route").version == "route-2"
    with pytest.raises(KeyError):
        book.use("bg.route", "route-2.u9")


def test_task_save_makes_new_set_and_keeps_current(book, settings):
    v = book.save("task.how_like_user.shared", {"text": "（系统说明）快交付。"}, CURRENT_TASK_PROMPT)
    u1 = f"{CURRENT_TASK_PROMPT}.u1"
    u2 = f"{CURRENT_TASK_PROMPT}.u2"
    assert v == u1
    assert settings.get("prompts.task_latest") == u1           # 整套版本号
    assert book.set_items(u1) == {"task.how_like_user.shared": u1}
    assert book.current_set() == CURRENT_TASK_PROMPT                               # 还没换上
    assert book.task_text("task.how_like_user.shared", u1) == "（系统说明）快交付。"
    assert book.task_text("task.how_like_user.shared", CURRENT_TASK_PROMPT) != "（系统说明）快交付。"
    v2 = book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    assert book.set_items(book.latest_set()) == {"task.how_like_user.shared": u1, "task.how_like_user.default": v2}
    assert book.latest_set() == u2


def test_restore_default_stores_none(book, settings):
    book.save("task.how_like_user.shared", {"text": "（系统说明）快交付。"}, CURRENT_TASK_PROMPT)
    book.use("task.how_like_user.shared", "default")
    assert settings.get("prompts.task_latest") is None      # 跟着程序内置那套走，不钉死名字
    assert book.candidate() == CURRENT_TASK_PROMPT
    assert book.editing_version("task.how_like_user.shared") == catalog.default_version("task.how_like_user.shared")


def test_restore_default_on_user_current_shows_builtin_as_latest(book, settings):
    book.save("task.how_like_user.shared", {"text": "（系统说明）快交付。"}, CURRENT_TASK_PROMPT)
    settings.set("prompts.task_version", book.latest_set())  # 用户那套已经在用
    book.use("task.how_like_user.shared", "default")
    assert settings.get("prompts.task_latest") is None
    assert book.latest_set() == CURRENT_TASK_PROMPT          # 不能再把在用的用户那套当“最新”显示
    assert book.editing_version("task.how_like_user.shared") == catalog.default_version("task.how_like_user.shared")


def test_set_latest_builtin_stores_none_and_legacy_is_unknown(book, settings):
    book.save("task.how_like_user.shared", {"text": "一"}, CURRENT_TASK_PROMPT)
    book.set_latest(CURRENT_TASK_PROMPT)
    assert settings.get("prompts.task_latest") is None
    for legacy in ("stage0-1", "stage1-1", "stage2-1", "stage2-2"):
        with pytest.raises(KeyError):
            book.set_latest(legacy)


def test_reconcile_clears_pinned_builtin_latest(book, settings):
    settings.set("prompts.task_latest", CURRENT_TASK_PROMPT)          # 旧数据：钉死了内置名字
    book.reconcile_defaults()
    assert settings.get("prompts.task_latest") is None


def test_untested_only(book):
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    assert not book.untested_only(CURRENT_TASK_PROMPT, book.latest_set())
    book.save("task.how_like_user.lookup_first", {"text": "【速写】"}, book.editing_version("task.how_like_user.lookup_first"))
    assert not book.untested_only(CURRENT_TASK_PROMPT, book.latest_set())


def test_used_follows_tasks_table(book, tasks, history):
    assert not book.used("stage2-2")
    tasks.create(history.new_session("p"), "测试", "client", prompt_version="stage2-2")
    assert book.used("stage2-2")
    assert book.used(book.current_set())                   # 在用的那套也算用过


def test_reconcile_disables_incompatible_bg_edit(book, monkeypatch):
    book.save("bg.route", route_parts(), "route-2")
    # 程序升级：route 的默认变成 route-2，并且 user 段多了一个 $extra
    real = catalog.default_parts
    def fake_parts(item_id, base=None):
        p = real(item_id, base)
        return {**p, "user": p["user"] + "\n$extra"} if item_id == "bg.route" else p
    monkeypatch.setattr(catalog, "default_parts", fake_parts)
    monkeypatch.setattr(catalog, "default_version",
                        lambda i, _r=catalog.default_version: "route-3" if i == "bg.route" else _r(i))
    assert book.reconcile_defaults() == ["bg.route"]
    assert book.editing_version("bg.route") == "route-3"
    assert book.notice("bg.route")
    book.save("bg.route", fake_parts("bg.route"), "route-3")
    assert not book.notice("bg.route")


def test_reconcile_keeps_compatible_edit_and_flags_default_updated(book, monkeypatch):
    book.save("bg.route", route_parts(), "route-2")
    monkeypatch.setattr(catalog, "default_version",
                        lambda i, _r=catalog.default_version: "route-3" if i == "bg.route" else _r(i))
    assert book.reconcile_defaults() == []
    assert book.editing_version("bg.route") == "route-2.u1" and book.default_updated("bg.route")


def test_reconcile_rebases_task_set(book, settings, monkeypatch):
    import megent.prompts.book as bk
    book.save("task.system", {"text": catalog.default_parts("task.system")["text"]}, CURRENT_TASK_PROMPT)
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage3-2")
    real = catalog.default_parts
    monkeypatch.setattr(catalog, "default_parts",
                        lambda i, base=None: {"text": real("task.system", base)["text"] + " $left"} if i == "task.system" else real(i, base))
    assert book.reconcile_defaults() == ["task.system"]
    assert settings.get("prompts.task_latest") is None
    assert book.candidate() == "stage3-2"


def test_reconcile_rebases_incompatible_current_set(book, settings, monkeypatch):
    import megent.prompts.book as bk
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    book.save("task.system", {"text": catalog.default_parts("task.system")["text"]}, CURRENT_TASK_PROMPT)
    old_set = book.latest_set()
    settings.set("prompts.task_version", old_set)           # 这套正在用
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage3-2")
    real = catalog.default_parts
    monkeypatch.setattr(catalog, "default_parts",
                        lambda i, base=None: {"text": real("task.system", base)["text"] + " $left"} if i == "task.system" else real(i, base))
    assert book.reconcile_defaults() == ["task.system"]
    assert settings.get("prompts.task_version") == "stage3-2.u1"
    assert book.set_items("stage3-2.u1") == {"task.how_like_user.default": f"{CURRENT_TASK_PROMPT}.u1"}
    assert settings.get("prompts.task_latest") == "stage3-2.u1"
    assert book.notice("task.system")
    assert book.reconcile_defaults() == []


def test_reconcile_current_set_with_nothing_left_goes_builtin(book, settings, monkeypatch):
    import megent.prompts.book as bk
    book.save("task.system", {"text": catalog.default_parts("task.system")["text"]}, CURRENT_TASK_PROMPT)
    settings.set("prompts.task_version", book.latest_set())
    settings.set("prompts.task_latest", None)                # 在用的就是最新的
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage3-2")
    real = catalog.default_parts
    monkeypatch.setattr(catalog, "default_parts",
                        lambda i, base=None: {"text": real("task.system", base)["text"] + " $left"} if i == "task.system" else real(i, base))
    assert book.reconcile_defaults() == ["task.system"]
    assert settings.get("prompts.task_version") == "stage3-2"
    assert settings.get("prompts.task_latest") is None


def test_reconcile_leaves_compatible_current_set(book, settings, monkeypatch):
    import megent.prompts.book as bk
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    cur = book.latest_set()
    settings.set("prompts.task_version", cur)
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage3-2")
    assert book.reconcile_defaults() == []
    assert settings.get("prompts.task_version") == cur        # 兼容的走正常换版流程


def test_reconcile_rebases_keeping_compatible_task_items(book, settings, monkeypatch):
    import megent.prompts.book as bk
    book.save("task.how_like_user.default", {"text": "跑命令。"}, book.editing_version("task.how_like_user.default"))
    book.save("task.system", {"text": catalog.default_parts("task.system")["text"]}, CURRENT_TASK_PROMPT)
    monkeypatch.setattr(bk, "CURRENT_TASK_PROMPT", "stage3-2")
    real = catalog.default_parts
    monkeypatch.setattr(catalog, "default_parts",
                        lambda i, base=None: {"text": real("task.system", base)["text"] + " $left"} if i == "task.system" else real(i, base))
    assert book.reconcile_defaults() == ["task.system"]
    assert book.latest_set() == "stage3-2.u1"
    assert book.set_items("stage3-2.u1") == {"task.how_like_user.default": f"{CURRENT_TASK_PROMPT}.u1"}
    assert book.reconcile_defaults() == []


def test_task_use_reuses_existing_set_and_other_item(book):
    v1 = book.save("task.how_like_user.shared", {"text": "一"}, CURRENT_TASK_PROMPT)
    set1 = book.latest_set()
    book.save("task.how_like_user.shared", {"text": "二"}, v1)
    assert book.latest_set() != set1
    book.use("task.how_like_user.shared", v1)
    assert book.latest_set() == set1

