"""自动探测供应商可用模型，并结合接口元数据与模型家族规则推断支持的能力（思考、工具、图像、文档、音频、联网）。"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from megent.logs import log_event
from megent.models.catalog import ProviderConfig, ProviderKind, ZHIPU_BASE_URL
from megent.models.gateway import format_error_detail
from megent.models.thinking import caps_key

log = logging.getLogger("megent.models.discover")

DISCOVER_TIMEOUT_S = 12.0
MAX_DISCOVERED_MODELS = 200
ANTHROPIC_VERSION = "2023-06-01"

CAPABILITY_ORDER: tuple[str, ...] = (
    "thinking",
    "tools",
    "vision",
    "pdf",
    "audio",
    "web_search",
)

_DEFAULT_BASE_URLS: dict[ProviderKind, str] = {
    ProviderKind.ANTHROPIC: "https://api.anthropic.com",
    ProviderKind.OPENAI: "https://api.openai.com/v1",
    ProviderKind.GEMINI: "https://generativelanguage.googleapis.com/v1beta",
    ProviderKind.DEEPSEEK: "https://api.deepseek.com",
    ProviderKind.DASHSCOPE: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ProviderKind.MOONSHOT: "https://api.moonshot.cn/v1",
    ProviderKind.ZHIPU: ZHIPU_BASE_URL.rstrip("/"),
}

_NON_CHAT_RE = re.compile(
    r"(?:^|[-_/:])("
    r"text-embedding|embedding|embed|rerank|bge-|m3e-|gte-|"
    r"whisper|tts|speech|audio-transcribe|transcribe|scribe|"
    r"dall-e|imagen|flux|stable-diffusion|midjourney|cogview|wanx|kolors|"
    r"veo|sora|kling|cogvideo|"
    r"moderation|omni-moderation|aqa|lyria|"
    r"babbage|davinci|curie|ada"
    r")(?:[-_/:.]|$)",
    re.IGNORECASE,
)

_VERSIONED_PREFIX_RE = re.compile(r"^[a-z0-9_-]+/")


@dataclass(frozen=True)
class DiscoveredModel:
    id: str
    display_name: str | None = None
    context_length: int | None = None
    capabilities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "capabilities": list(self.capabilities),
        }
        if self.display_name and self.display_name != self.id:
            out["display_name"] = self.display_name
        if self.context_length is not None and self.context_length > 0:
            out["context_length"] = self.context_length
        return out


def _is_non_chat_model(model_id: str, raw: dict[str, Any] | None = None) -> bool:
    if raw:
        methods = raw.get("supportedGenerationMethods")
        if isinstance(methods, list) and methods and "generateContent" not in methods:
            return True
        mtype = raw.get("type") or raw.get("object_type")
        if isinstance(mtype, str) and mtype.lower() in ("embedding", "rerank", "audio", "image", "moderation"):
            return True
    # 明确包含 chat / gpt-4o-audio / gemini / omni 的多模态对话模型不误杀
    low = model_id.lower()
    if "omni" in low and "moderation" not in low:
        return False
    if "audio-preview" in low or "gpt-4o-audio" in low:
        return False
    return bool(_NON_CHAT_RE.search(low))


def _extract_context_length(raw: dict[str, Any] | None) -> int | None:
    if not isinstance(raw, dict):
        return None
    for key in ("context_length", "context_window", "inputTokenLimit", "max_input_tokens", "max_context_length"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1000:
            return val
    top = raw.get("top_provider")
    if isinstance(top, dict):
        val = top.get("context_length")
        if isinstance(val, int) and not isinstance(val, bool) and val >= 1000:
            return val
    return None


def _bool_flag(mapping: dict[str, Any], *keys: str) -> bool | None:
    for k in keys:
        if k in mapping and isinstance(mapping[k], bool):
            return mapping[k]
    return None


def _strip_vendor_prefix(model_id: str) -> str:
    low = model_id.strip().lower()
    while _VERSIONED_PREFIX_RE.match(low):
        low = low.split("/", 1)[1]
    return low


def _heuristics_for(model_id: str, kind: ProviderKind) -> dict[str, bool]:
    m = _strip_vendor_prefix(model_id)
    caps: dict[str, bool] = {}

    # 1. Claude 系列
    if "claude" in m:
        is_modern = not re.search(r"claude-(?:1|2|instant)", m)
        if is_modern:
            caps["tools"] = True
            caps["vision"] = True
        if re.search(r"claude-(?:3[-.]5|3[-.]7|4|5|sonnet-4|opus-4|haiku-4)", m):
            caps["pdf"] = True
        if (
            re.search(r"claude-(?:3[-.]7|4|5|sonnet-4|opus-4|haiku-4[-.]5)", m)
            or "thinking" in m
        ):
            caps["thinking"] = True
        return caps

    # 2. OpenAI GPT / o-series
    if re.match(r"^(?:o[134](?:$|[-.])|gpt-|chatgpt-)", m):
        if re.match(r"^o[134](?:$|[-.])", m):
            caps["thinking"] = True
            is_early_mini = m.startswith(("o1-mini", "o1-preview"))
            if not is_early_mini:
                caps["tools"] = True
            if not is_early_mini and not m.startswith("o3-mini"):
                caps["vision"] = True
            return caps
        if "search" in m:
            caps["web_search"] = True
        if "audio" in m:
            caps["audio"] = True
        if m.startswith(("gpt-5", "gpt-4.5", "gpt-4.1", "gpt-4o", "chatgpt-4o")):
            caps["tools"] = True
            caps["vision"] = True
            caps["pdf"] = True
            if m.startswith("gpt-5"):
                caps["thinking"] = True
            return caps
        if m.startswith("gpt-4-turbo") or "vision" in m:
            caps["tools"] = True
            caps["vision"] = True
            return caps
        caps["tools"] = True
        return caps

    # 3. Gemini 系列
    if "gemini" in m:
        caps["tools"] = True
        caps["vision"] = True
        caps["pdf"] = True
        if re.search(r"gemini-(?:1\.5|2|3|flash|pro|exp)", m):
            caps["audio"] = True
        if re.search(r"gemini-(?:2\.5|3)", m) or "thinking" in m:
            caps["thinking"] = True
        return caps

    # 4. DeepSeek 系列
    if "deepseek" in m:
        caps["tools"] = True
        if any(tok in m for tok in ("r1", "reasoner", "thinking", "v3.1", "v3.2", "v3-1", "v3-2")):
            caps["thinking"] = True
        if "vl" in m or "janus" in m:
            caps["vision"] = True
        return caps

    # 5. Qwen / QwQ / QVQ 系列
    if any(tok in m for tok in ("qwen", "qwq", "qvq")):
        if "qvq" in m:
            caps["thinking"] = True
            caps["vision"] = True
        else:
            caps["tools"] = True
        if "qwq" in m or "qwen3" in m or "qwen-3" in m or "thinking" in m:
            caps["thinking"] = True
        if "-vl" in m or "vl-" in m or "vl" in m.split("-") or "omni" in m:
            caps["vision"] = True
        if "omni" in m or "audio" in m:
            caps["audio"] = True
        return caps

    # 6. Moonshot / Kimi 系列
    if "kimi" in m or "moonshot" in m:
        caps["tools"] = True
        if any(tok in m for tok in ("thinking", "k1.5", "k2.5", "k2-5")):
            caps["thinking"] = True
        if any(tok in m for tok in ("vision", "k2.5", "k2-5", "vl")):
            caps["vision"] = True
        return caps

    # 7. Zhipu / GLM 系列
    if "glm" in m:
        caps["tools"] = True
        if any(tok in m for tok in ("z1", "glm-4.5", "glm-4.6", "glm-4.7", "glm-5", "thinking")):
            caps["thinking"] = True
        if re.search(r"glm-[0-9.]+v\b", m) or "vision" in m:
            caps["vision"] = True
        return caps

    # 8. MiniMax 系列
    if "minimax" in m or m.startswith("abab"):
        caps["tools"] = True
        if re.search(r"(?:^|[-_])m[123](?:$|[-_.])", m) or "thinking" in m:
            caps["thinking"] = True
        if any(tok in m for tok in ("vl", "vision", "01")):
            caps["vision"] = True
        return caps

    # 9. Grok 系列
    if "grok" in m:
        caps["tools"] = True
        if any(tok in m for tok in ("grok-3-mini", "grok-4", "thinking", "reasoning")):
            caps["thinking"] = True
        if any(tok in m for tok in ("vision", "grok-3", "grok-4")):
            caps["vision"] = True
        return caps

    # 10. Perplexity Sonar 系列
    if "sonar" in m:
        caps["web_search"] = True
        if "reasoning" in m or "deep-research" in m:
            caps["thinking"] = True
        return caps

    # 11. Llama / Mistral / Pixtral / Doubao / Seed / 通用规则
    if any(tok in m for tok in ("thinking", "reasoner", "reasoning", "-r1", "r1-")):
        caps["thinking"] = True
    if any(tok in m for tok in ("vision", "-vl", "vl-", "pixtral", "multimodal", "llama-4", "llama4")):
        caps["vision"] = True
    if any(tok in m for tok in ("audio", "omni")):
        caps["audio"] = True
    if any(tok in m for tok in (":online", "-online", "web-search", "search-preview")):
        caps["web_search"] = True

    if kind in (ProviderKind.ANTHROPIC, ProviderKind.GEMINI):
        caps.setdefault("tools", True)
        caps.setdefault("vision", True)
        caps.setdefault("pdf", True)
    else:
        caps.setdefault("tools", True)
    return caps


def infer_capabilities(
    model_id: str,
    kind: ProviderKind,
    raw: dict[str, Any] | None = None,
    *,
    thinking_caps: dict[str, Any] | None = None,
    has_vision_override: bool = False,
) -> tuple[str, ...]:
    """合并接口原生能力字段、本地已探测记录和模型家族规则，输出排序固定的能力列表。"""
    resolved: dict[str, bool] = _heuristics_for(model_id, kind)

    if isinstance(raw, dict):
        # 1. capabilities 对象（OpenRouter / LiteLLM / NewAPI 等）
        cap_obj = raw.get("capabilities")
        if isinstance(cap_obj, dict):
            mapping = {
                "thinking": _bool_flag(cap_obj, "thinking", "reasoning"),
                "tools": _bool_flag(cap_obj, "tools", "tool_use", "function_calling"),
                "vision": _bool_flag(cap_obj, "vision", "image_input", "images"),
                "pdf": _bool_flag(cap_obj, "pdf", "pdf_input", "file_input", "documents"),
                "audio": _bool_flag(cap_obj, "audio", "audio_input"),
                "web_search": _bool_flag(cap_obj, "web_search", "search", "online"),
            }
            for key, val in mapping.items():
                if val is not None:
                    resolved[key] = val

        # 2. architecture.input_modalities / input_modalities / modalities
        modalities: list[str] = []
        arch = raw.get("architecture")
        if isinstance(arch, dict) and isinstance(arch.get("input_modalities"), list):
            modalities.extend(str(x).lower() for x in arch["input_modalities"])
        for field in ("input_modalities", "modalities"):
            val = raw.get(field)
            if isinstance(val, list):
                modalities.extend(str(x).lower() for x in val)
        if modalities:
            if "image" in modalities or "images" in modalities:
                resolved["vision"] = True
            if "audio" in modalities:
                resolved["audio"] = True
            if any(tok in modalities for tok in ("file", "pdf", "document", "documents")):
                resolved["pdf"] = True

        # 3. supported_parameters（OpenRouter 等）
        params = raw.get("supported_parameters")
        if isinstance(params, list):
            pset = {str(x).lower() for x in params}
            if "tools" in pset or "tool_choice" in pset:
                resolved["tools"] = True
            if "reasoning" in pset or "include_reasoning" in pset:
                resolved["thinking"] = True

        # 4. Gemini 顶层 thinking 字段
        if isinstance(raw.get("thinking"), bool):
            resolved["thinking"] = raw["thinking"]

    # 5. MEgent 自己已探测/配置过的能力记录
    if isinstance(thinking_caps, dict) and not thinking_caps.get("provisional"):
        if thinking_caps.get("on_shape") not in (None, "", "none") or thinking_caps.get("effort"):
            resolved["thinking"] = True
    if has_vision_override:
        resolved["vision"] = True

    return tuple(c for c in CAPABILITY_ORDER if resolved.get(c))


def _normalize_base_url(kind: ProviderKind, base_url: str | None) -> str:
    raw = (base_url or "").strip()
    if kind in (ProviderKind.OPENAI_COMPAT, ProviderKind.ANTHROPIC_COMPAT):
        if not raw:
            raise ValueError("请先填写接口地址")
    if raw:
        parsed = urlsplit(raw)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("接口地址必须以 https:// 开头且包含有效域名")
        return raw.rstrip("/")
    return _DEFAULT_BASE_URLS[kind].rstrip("/")


def _endpoint_candidates(kind: ProviderKind, base: str) -> list[str]:
    if kind is ProviderKind.GEMINI:
        if base.endswith("/models"):
            return [base]
        return [f"{base}/models"]
    if base.endswith("/models"):
        return [base]
    # 已经带版本后缀（如 /v1、/v4、/v1beta、/compatible-mode/v1）时优先直接拼 /models
    if re.search(r"/v\d+(?:beta\d*)?$", base, re.IGNORECASE):
        return [f"{base}/models"]
    return [f"{base}/v1/models", f"{base}/models"]


def _header_variants(kind: ProviderKind, api_key: str) -> list[dict[str, str]]:
    if kind is ProviderKind.ANTHROPIC:
        return [{"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}]
    if kind is ProviderKind.ANTHROPIC_COMPAT:
        # 兼容中转站有的认 x-api-key，有的 /v1/models 走 Bearer；先同时带，若被拒再拆开重试
        return [
            {"x-api-key": api_key, "Authorization": f"Bearer {api_key}", "anthropic-version": ANTHROPIC_VERSION},
            {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION},
            {"Authorization": f"Bearer {api_key}"},
        ]
    if kind is ProviderKind.GEMINI:
        return [{"x-goog-api-key": api_key}]
    return [{"Authorization": f"Bearer {api_key}"}]


def _extract_raw_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "models", "items"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _extract_model_id(kind: ProviderKind, raw: dict[str, Any]) -> str | None:
    if kind is ProviderKind.GEMINI:
        name = raw.get("name") or raw.get("id")
        if isinstance(name, str) and name.strip():
            clean = name.strip()
            return clean[7:] if clean.startswith("models/") else clean
        return None
    val = raw.get("id") or raw.get("model") or raw.get("name")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _proxy_for_settings(settings) -> str | None:
    if settings is None:
        return None
    proxy = settings.get("host.proxy")
    if isinstance(proxy, dict):
        return proxy.get("https") or proxy.get("http")
    return None


async def discover_models(
    kind: ProviderKind,
    api_key: str,
    base_url: str | None = None,
    *,
    settings=None,
    provider_id: str | None = None,
    redactor=None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = DISCOVER_TIMEOUT_S,
) -> list[DiscoveredModel]:
    """请求供应商的模型列表接口，解析可用对话模型及其能力。"""
    base = _normalize_base_url(kind, base_url)
    endpoints = _endpoint_candidates(kind, base)
    header_sets = _header_variants(kind, api_key)

    proxy = _proxy_for_settings(settings) if transport is None else None
    client_kwargs: dict[str, Any] = {
        "timeout": httpx.Timeout(timeout, connect=min(5.0, timeout)),
        "follow_redirects": True,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    elif proxy:
        client_kwargs["proxy"] = proxy

    last_error: str | None = None
    payload: Any = None

    async with httpx.AsyncClient(**client_kwargs) as client:
        for url in endpoints:
            query = {"pageSize": 100} if kind is ProviderKind.GEMINI else (
                {"limit": 100} if kind is ProviderKind.ANTHROPIC else None
            )
            found = False
            for headers in header_sets:
                try:
                    resp = await client.get(url, headers=headers, params=query)
                except Exception as exc:
                    last_error = format_error_detail(exc, cause=type(exc).__name__, redactor=redactor)
                    break  # 网络错误换 header 也没用
                if resp.status_code == 200:
                    try:
                        payload = resp.json()
                    except Exception:
                        last_error = "接口返回了非 JSON 内容"
                        continue
                    found = True
                    break
                body_snippet = ""
                try:
                    body = resp.json()
                    if isinstance(body, dict):
                        err = body.get("error")
                        if isinstance(err, dict):
                            body_snippet = str(err.get("message") or err.get("msg") or "")
                        elif isinstance(err, str):
                            body_snippet = err
                        elif isinstance(body.get("message"), str):
                            body_snippet = body["message"]
                except Exception:
                    body_snippet = (resp.text or "").strip()[:160]
                raw_msg = f"HTTP {resp.status_code}" + (f": {body_snippet}" if body_snippet else "")
                last_error = redactor.redact(raw_msg).text if redactor is not None else raw_msg
                # 404 说明路径不对，直接试下一个候选路径
                if resp.status_code == 404:
                    break
                # 400/401/403 在多 header 变体下可尝试下一种鉴权头
                if resp.status_code not in (400, 401, 403):
                    break
            if found:
                break

    if payload is None:
        log_event(log, "models.discover_failed", kind=kind.value, error=last_error or "unknown")
        raise RuntimeError(last_error or "无法探测可用模型")

    all_thinking_caps = (settings.get("models.thinking_caps") or {}) if settings is not None else {}
    vision_list = (settings.get("models.vision") or []) if settings is not None else []
    vision_models = {
        item.get("model") for item in vision_list
        if isinstance(item, dict) and provider_id and item.get("provider") == provider_id
    }
    cfg = ProviderConfig(provider_id or "", kind, base_url or None, 128000) if provider_id else None

    seen: set[str] = set()
    models: list[DiscoveredModel] = []
    for raw in _extract_raw_items(payload):
        model_id = _extract_model_id(kind, raw)
        if not model_id or model_id in seen:
            continue
        if _is_non_chat_model(model_id, raw):
            continue
        seen.add(model_id)
        t_caps = all_thinking_caps.get(caps_key(cfg, model_id)) if cfg is not None else None
        display = raw.get("display_name") or raw.get("displayName")
        if not isinstance(display, str) or not display.strip():
            display = None
        else:
            display = display.strip()
        models.append(DiscoveredModel(
            id=model_id,
            display_name=display,
            context_length=_extract_context_length(raw),
            capabilities=infer_capabilities(
                model_id, kind, raw,
                thinking_caps=t_caps,
                has_vision_override=model_id in vision_models,
            ),
        ))
        if len(models) >= MAX_DISCOVERED_MODELS:
            break

    return models
