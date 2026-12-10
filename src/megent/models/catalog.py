"""模型目录与模型工厂（设计第 7.6、10 节）：从设置读出供应商和三个槽位，按供应商类型造 AgentScope 模型。"""
from dataclasses import dataclass
from enum import StrEnum

from megent.harness import limits
from agentscope.credential import (AnthropicCredential, DashScopeCredential, DeepSeekCredential,
                                   GeminiCredential, MoonshotCredential, OpenAICredential)
from agentscope.model import (AnthropicChatModel, ChatModelBase, DashScopeChatModel, DeepSeekChatModel,
                              GeminiChatModel, MoonshotChatModel, OpenAIChatModel)

ZHIPU_BASE_URL = "https://open.bigmodel.cn/api/paas/v4/"


class ProviderKind(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GEMINI = "gemini"
    DEEPSEEK = "deepseek"
    DASHSCOPE = "dashscope"
    MOONSHOT = "moonshot"
    ZHIPU = "zhipu"
    OPENAI_COMPAT = "openai_compat"
    ANTHROPIC_COMPAT = "anthropic_compat"


class Slot(StrEnum):
    WORK = "work"
    BACKGROUND = "background"
    SCREEN = "screen"


@dataclass(frozen=True)
class ProviderConfig:
    id: str
    kind: ProviderKind
    base_url: str | None
    context_size: int
    max_output_tokens: int = limits.DEFAULT_MAX_OUTPUT_TOKENS


@dataclass(frozen=True)
class SlotChoice:
    provider_id: str
    model: str


def load_providers(settings) -> dict[str, ProviderConfig]:
    return {p["id"]: ProviderConfig(p["id"], ProviderKind(p["kind"]), p.get("base_url"), p["context_size"],
                                          p.get("max_output_tokens", limits.DEFAULT_MAX_OUTPUT_TOKENS))
            for p in settings.get("models.providers")}


def _choice(settings, slot: Slot) -> SlotChoice | None:
    v = settings.get("models.slots").get(slot.value)
    return SlotChoice(v["provider"], v["model"]) if v else None


def slot_choice(settings, slot: Slot) -> SlotChoice | None:
    c = _choice(settings, slot)
    if c is None and slot is Slot.BACKGROUND:
        return _choice(settings, Slot.WORK)  # 后台没设就用干活的；屏幕槽位不回退（第 7.6 节）
    return c


_MODEL_CLASS = {
    ProviderKind.ANTHROPIC: AnthropicChatModel, ProviderKind.ANTHROPIC_COMPAT: AnthropicChatModel,
    ProviderKind.OPENAI: OpenAIChatModel, ProviderKind.OPENAI_COMPAT: OpenAIChatModel,
    ProviderKind.ZHIPU: OpenAIChatModel, ProviderKind.GEMINI: GeminiChatModel,
    ProviderKind.DEEPSEEK: DeepSeekChatModel, ProviderKind.DASHSCOPE: DashScopeChatModel,
    ProviderKind.MOONSHOT: MoonshotChatModel,
}


def build_model(cfg: ProviderConfig, model_name: str, api_key: str,
                max_output_tokens: int | None = None, *,
                thinking: str | None = None, effort: str | None = None,
                caps: dict | None = None, thinking_spec=None) -> ChatModelBase:
    common: dict = dict(model=model_name, stream=True, max_retries=0, context_size=cfg.context_size)
    if thinking_spec is None and (thinking is not None or effort is not None):
        from megent.models.thinking import resolve_thinking
        thinking_spec = resolve_thinking(cfg.kind, thinking or "on", effort or "medium", caps)
    param_kwargs: dict = {}
    extra_body: dict | None = None
    if max_output_tokens is not None:
        param_kwargs["max_tokens"] = max_output_tokens
    if thinking_spec is not None:
        from megent.models.thinking import apply_thinking_to_params
        t_params, extra_body, _ = apply_thinking_to_params(cfg.kind, thinking_spec, max_output_tokens)
        param_kwargs.update(t_params)
    if param_kwargs:
        common["parameters"] = _MODEL_CLASS[cfg.kind].Parameters(**param_kwargs)
    match cfg.kind:
        case ProviderKind.ANTHROPIC:
            return AnthropicChatModel(AnthropicCredential(api_key=api_key), **common)
        case ProviderKind.ANTHROPIC_COMPAT:
            return AnthropicChatModel(AnthropicCredential(api_key=api_key, base_url=cfg.base_url), **common)
        case ProviderKind.OPENAI:
            return OpenAIChatModel(OpenAICredential(api_key=api_key), **common)
        case ProviderKind.OPENAI_COMPAT:
            return OpenAIChatModel(OpenAICredential(api_key=api_key, base_url=cfg.base_url), **common)
        case ProviderKind.ZHIPU:
            if extra_body is not None:
                common["extra_body"] = extra_body
            return OpenAIChatModel(OpenAICredential(api_key=api_key, base_url=ZHIPU_BASE_URL), **common)
        case ProviderKind.GEMINI:
            return GeminiChatModel(GeminiCredential(api_key=api_key), **common)
        case ProviderKind.DEEPSEEK:
            return DeepSeekChatModel(DeepSeekCredential(api_key=api_key), **common)
        case ProviderKind.DASHSCOPE:
            return DashScopeChatModel(DashScopeCredential(api_key=api_key), **common)
        case ProviderKind.MOONSHOT:
            return MoonshotChatModel(MoonshotCredential(api_key=api_key), **common)
    raise ValueError(f"unknown provider kind: {cfg.kind}")
