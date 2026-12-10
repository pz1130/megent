from megent.prompts.templates import ALL_IDS, load_default


def test_no_personal_name_in_bg_templates():
    for tid in ALL_IDS:
        t = load_default(tid)
        assert "J" + "C" not in t.system and "J" + "C" not in t.user, tid
