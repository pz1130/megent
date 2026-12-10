import pytest
from megent.models.catalog import (ProviderKind, ProviderConfig, Slot, SlotChoice, build_model,
                                   load_providers, slot_choice, ZHIPU_BASE_URL)

# 2026-11-11：这三家的凭证类 base_url 是非空字段、默认官方地址（传 None 会报错），故期望值是官方地址而非 None
CASES = [
    ("anthropic", None, "AnthropicChatModel", None),
    ("anthropic_compat", "https://proxy.example/v1", "AnthropicChatModel", "https://proxy.example/v1"),
    ("openai", None, "OpenAIChatModel", None),
    ("openai_compat", "https://llm.example/v1", "OpenAIChatModel", "https://llm.example/v1"),
    ("zhipu", None, "OpenAIChatModel", ZHIPU_BASE_URL),
    ("gemini", None, "GeminiChatModel", None),
    ("deepseek", None, "DeepSeekChatModel", "https://api.deepseek.com"),
    ("dashscope", None, "DashScopeChatModel", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ("moonshot", None, "MoonshotChatModel", "https://api.moonshot.cn/v1"),
]

@pytest.mark.parametrize("kind,base_url,cls,expect_url", CASES)
def test_build_model(kind, base_url, cls, expect_url):
    m = build_model(ProviderConfig("p", ProviderKind(kind), base_url, 64000), "m-1", "sk-test-1234567890")
    assert type(m).__name__ == cls
    assert m.model == "m-1" and m.stream is True and m.max_retries == 0 and m.context_size == 64000
    assert m.credential.api_key.get_secret_value() == "sk-test-1234567890"
    assert getattr(m.credential, "base_url", None) == expect_url

def test_load_providers(settings):
    settings.set("models.providers", [{"id": "a", "kind": "anthropic", "context_size": 200000, "base_url": None}])
    assert load_providers(settings) == {"a": ProviderConfig("a", ProviderKind.ANTHROPIC, None, 200000)}

def test_background_falls_back_to_work(settings):
    settings.set("models.slots", {"work": {"provider": "a", "model": "m"}, "background": None, "screen": None})
    assert slot_choice(settings, Slot.BACKGROUND) == SlotChoice("a", "m")

def test_screen_has_no_fallback(settings):
    settings.set("models.slots", {"work": {"provider": "a", "model": "m"}, "background": None, "screen": None})
    assert slot_choice(settings, Slot.SCREEN) is None

def test_work_unset_is_none(settings):
    assert slot_choice(settings, Slot.WORK) is None


from megent.harness import limits

def test_max_output_tokens_default_and_custom(settings):
    settings.set("models.providers", [
        {"id": "a", "kind": "anthropic", "context_size": 100000, "base_url": None},
        {"id": "b", "kind": "openai", "context_size": 100000, "base_url": None, "max_output_tokens": 2048}])
    p = load_providers(settings)
    assert p["a"].max_output_tokens == limits.DEFAULT_MAX_OUTPUT_TOKENS == 8192
    assert p["b"].max_output_tokens == 2048

@pytest.mark.parametrize("kind", ["anthropic", "openai", "deepseek", "moonshot", "dashscope", "gemini", "zhipu"])
def test_build_model_sets_max_tokens(kind):
    cfg = ProviderConfig(id="x", kind=ProviderKind(kind), context_size=100000, base_url=None, max_output_tokens=1234)
    m = build_model(cfg, "m", "k" * 20, max_output_tokens=1234)
    assert m.parameters.max_tokens == 1234
    assert build_model(cfg, "m", "k" * 20).parameters.max_tokens is None   # 不给就和阶段 1 一样
