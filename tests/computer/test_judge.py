# tests/computer/test_judge.py
import io

import pytest
from PIL import Image, ImageDraw

from megent.computer.api import Element, Panel, Window
from megent.computer.judge import ActContext, Scope, authorized, blocks_changed, crop_similar, judge_act, judge_open

CHROME = "com.google.Chrome"
WORK_WIN = Window(1, 100, CHROME, "账单", "normal", 0, 0, 1000, 800, 1)
PERSONAL_WIN = Window(2, 200, CHROME, "我的邮箱", "normal", 600, 0, 800, 800, 0)  # 压在工作窗口右半边上面
TERM = Window(3, 300, "com.apple.Terminal", "zsh", "normal", 0, 850, 400, 200, 2)
SCOPE = Scope("work", CHROME, 100, {"com.microsoft.Excel": frozenset({"work"})})


def ctx(target=None, focus=None, url="https://shop.example/", panel=None, windows=None, target2=None):
    return ActContext(windows or [WORK_WIN, PERSONAL_WIN, TERM], SCOPE, target, target2, focus, url, panel)


def btn(label, x=100, y=100, **kw):
    return Element("button", label, x, y, 80, 30, 1, **kw)


def test_authorized_windows_exclude_other_drawer_and_never_apps():
    assert [w.id for w in authorized([WORK_WIN, PERSONAL_WIN, TERM], SCOPE)] == [1]
    panel = Window(9, 555, "com.apple.appkit.xpc.openAndSavePanelService", "打开", "panel", 100, 100, 600, 400, 0, owner=1)
    assert 9 in [w.id for w in authorized([WORK_WIN, panel], SCOPE)]


def test_plain_link_click_goes_through():
    v = judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=Element("link", "下载账单", 100, 100, 80, 20, 1)))
    assert v.kind == "do"


def test_unreadable_target_needs_prepare():
    assert judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=None)).kind == "prepare"
    assert judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=btn(""))).kind == "prepare"


def test_outward_and_payment_buttons():
    assert judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=btn("提交"))).kind == "prepare"
    v = judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=btn("立即支付")))
    assert v.kind == "refuse" and v.key == "computer.payment_blocked"
    assert judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=btn("好", default_button=True))).kind == "prepare"


def test_click_on_covered_point_refused():
    v = judge_act({"action": "click", "x": 700, "y": 100}, ctx(target=btn("下一页", 690, 90)))
    assert v.kind == "refuse" and v.key == "computer.covered" and v.severe  # 个人实例的窗口在上面


def test_never_app_click_is_severe():
    v = judge_act({"action": "click", "x": 50, "y": 900}, ctx(target=None))
    assert v.kind == "refuse" and v.key == "computer.app_never" and v.severe


def test_enter_in_textarea_needs_prepare():
    area = Element("textarea", "消息", 10, 600, 500, 80, 1, editable=True, multiline=True)
    assert judge_act({"action": "key", "keys": "Return"}, ctx(focus=area)).kind == "prepare"
    assert judge_act({"action": "key", "keys": "cmd+Return"}, ctx(focus=area)).kind == "prepare"


def test_enter_in_address_bar_and_search_box_goes_through():
    bar = Element("textfield", "地址", 10, 5, 900, 30, 1, editable=True, address_bar=True, value="https://a.com/")
    assert judge_act({"action": "key", "keys": "return"}, ctx(focus=bar)).kind == "do"
    bad = Element("textfield", "地址", 10, 5, 900, 30, 1, editable=True, address_bar=True, value="chrome://settings")
    assert judge_act({"action": "key", "keys": "return"}, ctx(focus=bad)).kind == "refuse"
    search = Element("searchfield", "搜索账单", 10, 50, 300, 30, 1, editable=True)
    assert judge_act({"action": "key", "keys": "return"}, ctx(focus=search)).kind == "do"


def test_type_rules():
    field = Element("textfield", "姓名", 10, 50, 300, 30, 1, editable=True)
    assert judge_act({"action": "type", "text": "江杰"}, ctx(focus=field)).kind == "do"
    assert judge_act({"action": "type", "text": "x"}, ctx(focus=btn("提交"))).key == "computer.type_not_field"


def test_type_with_newline_refused():
    field = Element("textarea", "消息", 10, 50, 300, 30, 1, editable=True, multiline=True)
    v = judge_act({"action": "type", "text": "你好\n"}, ctx(focus=field))
    assert v.kind == "refuse" and v.key == "computer.type_newline"


def test_type_dangerous_prefix_in_address_bar():
    bar = Element("textfield", "地址", 10, 5, 900, 30, 1, editable=True, address_bar=True)
    v = judge_act({"action": "type", "text": "  JavaScript:alert(1)"}, ctx(focus=bar))
    assert v.kind == "refuse" and v.key == "computer.type_prefix" and v.severe


@pytest.mark.parametrize("keys", ["cmd+c", "cmd+v", "cmd+alt+i", "F12", "cmd+,"])
def test_refused_keys(keys):
    field = Element("textfield", "x", 10, 50, 300, 30, 1, editable=True)
    assert judge_act({"action": "key", "keys": keys}, ctx(focus=field)).kind == "refuse"


def test_space_and_delete_outside_text_field_need_prepare():
    focus_btn = btn("归档")
    assert judge_act({"action": "key", "keys": "space"}, ctx(focus=focus_btn)).kind == "prepare"
    assert judge_act({"action": "key", "keys": "delete"}, ctx(focus=focus_btn)).kind == "prepare"


def test_browser_keys_only_in_browser():
    excel = Window(5, 500, "com.microsoft.Excel", "表", "normal", 0, 0, 800, 600, 0)
    cell = Element("textfield", "A1", 10, 10, 50, 20, 5, editable=True)
    scope_ctx = ActContext([excel], SCOPE, None, None, cell, None, None)
    assert judge_act({"action": "key", "keys": "cmd+w"}, scope_ctx).kind == "prepare"
    assert judge_act(
        {"action": "key", "keys": "cmd+w"},
        ctx(focus=Element("textfield", "x", 10, 50, 300, 30, 1, editable=True)),
    ).kind == "do"


def test_panel_cannot_be_clicked():
    p = Panel("open", 9, 1)
    v = judge_act({"action": "click", "x": 120, "y": 110}, ctx(target=btn("最近使用"), panel=p))
    assert v.kind == "refuse" and v.key == "computer.panel_use_tool"
    assert judge_act({"action": "key", "keys": "esc"}, ctx(panel=p)).kind == "do"


def test_drag_rules():
    s = Element("slider", "音量", 100, 100, 200, 20, 1)
    assert judge_act({"action": "drag", "x": 110, "y": 105, "x2": 250, "y2": 105},
                     ctx(target=s, target2=s)).kind == "do"
    assert judge_act({"action": "drag", "x": 110, "y": 105, "x2": 250, "y2": 105},
                     ctx(target=btn("文件"), target2=btn("废纸篓"))).kind == "prepare"
    assert judge_act({"action": "drag", "x": 110, "y": 105, "x2": 100, "y2": 900},
                     ctx(target=s, target2=None)).key == "computer.drag_out"


def test_blocked_url_refused_before_anything():
    v = judge_act({"action": "scroll", "x": 100, "y": 100, "dx": 0, "dy": 3}, ctx(url="chrome://settings"))
    assert v.kind == "refuse" and v.key == "computer.url_blocked" and v.severe


def test_judge_open():
    assert judge_open("com.apple.Terminal", None, SCOPE).key == "computer.app_never"
    assert judge_open("com.microsoft.Excel", None, SCOPE).kind == "do"
    assert judge_open("com.microsoft.Excel", None, Scope("personal", CHROME, 100, SCOPE.apps)).key == "computer.app_not_allowed"
    assert judge_open(None, "javascript:x", SCOPE).key == "computer.url_blocked"


def test_crop_similar_tolerates_small_changes():
    def png(color, dots=0):
        im = Image.new("RGB", (100, 100), color)
        for i in range(dots):
            im.putpixel((i % 100, i // 100), (0, 0, 0))
        b = io.BytesIO()
        im.save(b, "PNG")
        return b.getvalue()

    assert crop_similar(png((200, 200, 200)), png((210, 190, 205)))  # 颜色差 ≤ 24
    assert crop_similar(png((200, 200, 200)), png((200, 200, 200), dots=300))  # 3%
    assert not crop_similar(png((200, 200, 200)), png((200, 200, 200), dots=301))
    assert not crop_similar(png((200, 200, 200)), png((150, 200, 200)))


def test_blocks_changed_catches_small_change_and_respects_mask():
    def png(text):
        im = Image.new("RGB", (1280, 800), (255, 255, 255))
        ImageDraw.Draw(im).text((600, 400), text, fill=(0, 0, 0))
        b = io.BytesIO()
        im.save(b, "PNG")
        return b.getvalue()

    assert not blocks_changed(png("No. 6222 0001"), png("No. 6222 0001"), [])
    assert blocks_changed(png("No. 6222 0001"), png("No. 6222 0007"), [])
    assert not blocks_changed(png("No. 6222 0001"), png("No. 6222 0007"), [(560, 390, 200, 30)])


def test_omnibox_bare_hosts_and_ambiguous_values_fail_closed():
    for value, key in [
        ("feishu.cn", "computer.url_blocked"),
        ("foo.larksuite.com:443/s", "computer.url_blocked"),
        ("https://feishu。cn", "computer.url_blocked"),
        ("https://%66eishu.cn", "computer.url_blocked"),
        ("//feishu.cn", "computer.url_blocked"),
        ("example.com", "computer.address_ambiguous"),
        ("search words", "computer.address_ambiguous"),
    ]:
        # Some platforms report the omnibox as a search field.
        focus = Element("searchfield", "omnibox", 10, 5, 900, 30, 1,
                        editable=True, address_bar=True, value=value)
        for combo in ("return", "cmd+return", "ctrl+shift+enter", "kp_enter"):
            verdict = judge_act({"action": "key", "keys": combo}, ctx(focus=focus))
            assert (verdict.kind, verdict.key) == ("refuse", key)
