"""查询切词用的 jieba 词典闲置一阵就放掉、用时再载入：切出来的结果不变。"""
import threading

import pytest

import megent.search.tokenize as tk

@pytest.fixture(autouse=True)
def fresh_tokenizer():
    """每个测试都从没载入的状态开始、结束时放掉：加进去的用户词不留给别的测试。"""
    with tk._lock:
        tk._tokenizer = None
    yield
    with tk._lock:
        tk._tokenizer = None


QUERIES = ["我想查一下上周和张三讨论的预算报告", "长江大桥的设计方案", "MEgent 的 FTS5 索引"]


def test_released_after_idle_and_reloaded_with_same_result(monkeypatch):
    before = [tk.build_match([q]) for q in QUERIES]
    assert tk._tokenizer is not None
    monkeypatch.setattr(tk, "_last_use", tk._last_use - tk.IDLE_RELEASE_S - 1)   # 当作已经闲了够久
    tk._release_if_idle()
    assert tk._tokenizer is None
    after = [tk.build_match([q]) for q in QUERIES]
    assert after == before and tk._tokenizer is not None


def test_not_released_while_in_use():
    tk.build_match(["预算报告"])
    tk._release_if_idle()                        # 刚用过：不放，过一会儿再看
    assert tk._tokenizer is not None and tk._release_timer is not None


def test_user_words_survive_a_reload(monkeypatch):
    monkeypatch.setattr(tk, "_user_words", [])
    tk.add_user_words(["预算报告"])
    with_word = tk.build_match(["预算报告"])
    monkeypatch.setattr(tk, "_last_use", tk._last_use - tk.IDLE_RELEASE_S - 1)
    tk._release_if_idle()
    assert tk._tokenizer is None
    assert tk.build_match(["预算报告"]) == with_word == '"预算 算报 报告"'


def test_concurrent_queries_during_release_all_succeed(monkeypatch):
    expected = tk.build_match([QUERIES[0]])
    results, errors = [], []

    def query():
        try:
            for _ in range(20):
                results.append(tk.build_match([QUERIES[0]]))
        except Exception as e:                    # pragma: no cover - 出错时让断言显示出来
            errors.append(e)

    threads = [threading.Thread(target=query) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(20):
        monkeypatch.setattr(tk, "_last_use", 0.0)
        tk._release_if_idle()
    for t in threads:
        t.join()
    assert not errors and set(results) == {expected}
