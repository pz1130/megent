from megent.search.tokenize import (index_text, build_match, query_phrases, add_user_words,
                                    is_single_char_query, normalize)

def test_index_cjk_bigrams():
    assert index_text("周报须在周五前交给王总") == "周报 报须 须在 在周 周五 五前 前交 交给 给王 王总"

def test_index_mixed_and_nfkc():
    assert index_text("2026网络安全审计 We agree") == "2026 网络 络安 安全 全审 审计 We agree"
    assert index_text("ＡＢＣ１２３，审计") == "ABC123, 审计"
    assert index_text("A是B") == "A 是 B"

def test_query_dictionary_words_to_bigram_phrases():
    assert build_match(["长江大桥"]) == '"长江 江大 大桥"'
    assert build_match(["我的周报"]) == '"周报"'                       # 去掉停用词
    assert build_match(["周报 deadline"]) == '"周报" OR "deadline"'

def test_query_multiple_sayings_dedup():
    assert build_match(["周报", "weekly report", "周报"]) == '"周报" OR "weekly" OR "report"'

def test_single_char_only_gives_none():
    assert build_match(["王"]) is None
    assert is_single_char_query(["王"]) is True
    assert is_single_char_query(["王总"]) is False

def test_user_words_affect_query_only():
    add_user_words(["王总监"])
    assert '"王总 总监"' in build_match(["王总监的周报"])

def test_quotes_in_query_are_safe():
    assert build_match(['he said "agree"']) == '"he" OR "said" OR "agree"'

def test_normalize():
    assert normalize("ｗｅｅｋｌｙ") == "weekly"
