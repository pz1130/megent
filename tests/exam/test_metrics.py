from megent.exam.metrics import CorpusStats, corpus_stats, sentence_len, style_metrics

def test_sentence_len():
    assert sentence_len("一二三。四五。") == 2.5

def test_corpus_stats_never_words_and_catchphrases():
    s = corpus_stats(["结论先说。附件编号列出。结论如下。", "Please send 1) quote 2) SOW. Leverage nothing."])
    assert "赋能" in s.never_words and "leverage" not in s.never_words
    assert "结论" in s.catchphrases

def test_style_metrics_values():
    stats = CorpusStats(never_words=("赋能",), catchphrases={"结论": 10.0})
    m = style_metrics("一定要赋能。结论结论。", "结论先说。附件编号列出。", stats)
    assert m["never_used"] == 1 and m["certain"] > 0 and m["hedge"] == 0
    assert m["catchphrase_ratio"] > 1 and 0 <= m["sentence_len_gap"]
