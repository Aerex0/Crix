import json

import pytest

import incanta.brain.models as models
from incanta.brain.models import ModelInfo, candidates, parse_opencode, parse_openrouter, rank

OR_SAMPLE = [
    {"id": "z-ai/glm-5.3:free", "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": ["tools"], "context_length": 1000000, "architecture": {"input_modalities": ["text"]}},
    {"id": "liquid/lfm-3-1.7b:free", "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": ["tools"], "context_length": 262144, "architecture": {"input_modalities": ["text"]}},
    {"id": "google/gemma-4-31b-it:free", "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": ["tools"], "context_length": 262144, "architecture": {"input_modalities": ["text", "image"]}},
    {"id": "foo/notools:free", "pricing": {"prompt": "0", "completion": "0"}, "supported_parameters": [], "context_length": 1, "architecture": {}},
    {"id": "openai/gpt-paid", "pricing": {"prompt": "0.000001", "completion": "0.000002"}, "supported_parameters": ["tools"], "context_length": 1, "architecture": {}},
]


def test_openrouter_rank_free_tools_only():
    infos = [parse_openrouter(m) for m in OR_SAMPLE]
    ranked = rank(infos, "openrouter")
    assert ranked[0] == "z-ai/glm-5.3:free"
    assert "foo/notools:free" not in ranked and "openai/gpt-paid" not in ranked
    assert ranked[-1] == "liquid/lfm-3-1.7b:free"  # tiny models last
    assert rank(infos, "openrouter", "vision")[0] == "google/gemma-4-31b-it:free"


def test_parse_opencode():
    m = parse_opencode({
        "id": "deepseek-v4.1-flash-free", "type": "chat", "modalities": {"input": ["text", "image/png"]},
        "capabilities": {"tools": {"supported": True}}, "limit": {"context": 200000},
        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
        "api": {"chat-completions": {"base_url": "https://opencode.ai/inference/openai/v1"}},
    })
    assert m.free and m.tools and m.vision and m.chat_api
    resp = parse_opencode({"id": "x", "type": "chat", "api": {"responses": {}}, "capabilities": {"tools": {"supported": True}}})
    assert not resp.chat_api
    assert parse_opencode({"id": "e", "type": "embedding"}) is None


def test_candidates_cache_and_fallback(monkeypatch):
    calls = []

    def fake_list(provider, timeout=10.0):
        calls.append(provider)
        return [parse_openrouter(m) for m in OR_SAMPLE]

    monkeypatch.setattr(models, "list_models", fake_list)
    first = candidates("openrouter")
    assert first[0] == "z-ai/glm-5.3:free"
    assert candidates("openrouter") == first and calls == ["openrouter"]  # cached

    def offline(provider, timeout=10.0):
        raise OSError("offline")

    monkeypatch.setattr(models, "list_models", offline)
    assert candidates("openrouter", "fast") == models.STATIC_FALLBACKS["openrouter"][:6]
    assert candidates("openrouter", refresh=True) == first  # stale cache beats static list


def test_candidates_for_catalogue_less_provider():
    assert candidates("gemini")[0] == "gemini-flash-lite-latest"


@pytest.mark.parametrize("model, sees", [
    ("gemma4", True),
    ("glm5.3-flash", True),
    ("deepseekv4.1-flash-1214", True),
    ("sarvam-105b", False),
    ("glm5.3", False),
])
def test_vision_guess_knows_sarvam_model_names(monkeypatch, model, sees):
    monkeypatch.setattr(models, "_VISION_CACHE", {})
    assert models.supports_vision("sarvam", model) is sees
