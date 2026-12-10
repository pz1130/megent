import json
from importlib.resources import files
from megent.memory.blocks import BLOCKS, BOTH_OK_BLOCKS, OTHER_MATERIAL_BLOCKS, block_of

def test_blocks_match_appendix_and_strings():
    assert list(BLOCKS) == ["identity", "people", "projects", "expertise", "working", "speaking",
                            "deciding", "life", "collab"]
    assert sum(len(v) for v in BLOCKS.values()) == 42
    for lang in ("zh-Hans", "en"):
        cat = json.loads(files("megent.i18n").joinpath(f"{lang}.json").read_text(encoding="utf-8"))
        for b, subs in BLOCKS.items():
            assert f"map.{b}" in cat
            for s in subs:
                assert s.startswith(b + ".") and f"sub.{s}" in cat

def test_block_of_and_sets():
    assert block_of("speaking.never") == "speaking"
    assert BOTH_OK_BLOCKS == {"working", "speaking", "deciding", "collab"}
    assert OTHER_MATERIAL_BLOCKS == {"people", "projects", "expertise"}
