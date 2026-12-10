import httpx
import pytest

from megent.control.client_api import CLIENT_METHODS
from megent.models.catalog import ProviderKind
from megent.models.discover import discover_models, infer_capabilities
from megent.secrets.redact import Redactor


def _mock_transport(handler):
    return httpx.MockTransport(handler)


def test_models_discover_registered_in_client_methods():
    assert "models.discover" in CLIENT_METHODS


def test_infer_capabilities_from_heuristics():
    assert set(infer_capabilities("claude-opus-4-6", ProviderKind.ANTHROPIC)) == {
        "thinking", "tools", "vision", "pdf",
    }
    assert set(infer_capabilities("claude-3-haiku-20240307", ProviderKind.ANTHROPIC)) == {
        "tools", "vision",
    }
    assert set(infer_capabilities("gpt-4o", ProviderKind.OPENAI)) == {
        "tools", "vision", "pdf",
    }
    assert set(infer_capabilities("o3-mini", ProviderKind.OPENAI)) == {
        "thinking", "tools",
    }
    assert set(infer_capabilities("gemini-2.5-pro", ProviderKind.GEMINI)) == {
        "thinking", "tools", "vision", "pdf", "audio",
    }
    assert set(infer_capabilities("deepseek-reasoner", ProviderKind.DEEPSEEK)) == {
        "thinking", "tools",
    }
    assert set(infer_capabilities("MiniMax-M3.1-Flash", ProviderKind.OPENAI_COMPAT)) == {
        "thinking", "tools",
    }
    assert set(infer_capabilities("glm-4.5v", ProviderKind.ZHIPU)) == {
        "thinking", "tools", "vision",
    }
    assert set(infer_capabilities("kimi-k2-thinking", ProviderKind.MOONSHOT)) == {
        "thinking", "tools",
    }
    assert set(infer_capabilities("qwen3-235b-a22b", ProviderKind.DASHSCOPE)) == {
        "thinking", "tools",
    }
    assert set(infer_capabilities("sonar-reasoning-pro", ProviderKind.OPENAI_COMPAT)) == {
        "thinking", "web_search",
    }


def test_infer_capabilities_merges_api_metadata_and_local_caps():
    raw = {
        "id": "custom-model-x",
        "capabilities": {"vision": True, "web_search": True, "tools": False},
        "architecture": {"input_modalities": ["text", "image", "audio", "file"]},
        "supported_parameters": ["reasoning"],
    }
    caps = infer_capabilities("custom-model-x", ProviderKind.OPENAI_COMPAT, raw)
    assert caps == ("thinking", "vision", "pdf", "audio", "web_search")

    # 本地已探测过的 thinking_caps 与 models.vision 覆盖
    caps2 = infer_capabilities(
        "plain-custom-model",
        ProviderKind.OPENAI_COMPAT,
        thinking_caps={"off": True, "effort": True, "on_shape": "enabled", "checked_at": "2026-01-01T00:00:00Z"},
        has_vision_override=True,
    )
    assert "thinking" in caps2 and "vision" in caps2


@pytest.mark.asyncio
async def test_discover_anthropic_compat_path_and_header_fallback():
    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("x-api-key"), request.headers.get("authorization")))
        if str(request.url).endswith("/v1/models") and request.headers.get("x-api-key") and request.headers.get("authorization"):
            return httpx.Response(401, json={"error": {"message": "dual auth rejected"}})
        if str(request.url).endswith("/v1/models") and request.headers.get("x-api-key"):
            return httpx.Response(200, json={
                "data": [
                    {"id": "claude-sonnet-4-5-20250929", "display_name": "Claude Sonnet 4.5", "context_length": 200000},
                    {"id": "text-embedding-3-large"},
                ]
            })
        return httpx.Response(404)

    models = await discover_models(
        ProviderKind.ANTHROPIC_COMPAT,
        "sk-ant-test-secret-1234567890",
        "https://relay.example.com",
        transport=_mock_transport(handler),
    )
    assert len(models) == 1
    assert models[0].id == "claude-sonnet-4-5-20250929"
    assert models[0].display_name == "Claude Sonnet 4.5"
    assert models[0].context_length == 200000
    assert models[0].capabilities == ("thinking", "tools", "vision", "pdf")
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_discover_gemini_filters_non_generate_models():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-goog-api-key") == "AIza-test"
        return httpx.Response(200, json={
            "models": [
                {
                    "name": "models/gemini-2.5-pro",
                    "displayName": "Gemini 2.5 Pro",
                    "inputTokenLimit": 1048576,
                    "supportedGenerationMethods": ["generateContent"],
                    "thinking": True,
                },
                {
                    "name": "models/text-embedding-004",
                    "supportedGenerationMethods": ["embedContent"],
                },
            ]
        })

    models = await discover_models(
        ProviderKind.GEMINI,
        "AIza-test",
        transport=_mock_transport(handler),
    )
    assert [m.id for m in models] == ["gemini-2.5-pro"]
    assert models[0].context_length == 1048576
    assert "thinking" in models[0].capabilities and "vision" in models[0].capabilities


@pytest.mark.asyncio
async def test_discover_redacts_api_key_in_error():
    secret = "sk-ant-supersecretkey1234567890abcdef"
    redactor = Redactor(lambda: [secret])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"invalid key {secret}"}})

    with pytest.raises(RuntimeError) as exc_info:
        await discover_models(
            ProviderKind.OPENAI,
            secret,
            redactor=redactor,
            transport=_mock_transport(handler),
        )
    assert secret not in str(exc_info.value)
    assert "HTTP 401" in str(exc_info.value)
