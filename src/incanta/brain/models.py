"""Which models can look at screenshots."""

from __future__ import annotations

import re

_VISION_HINT = re.compile(r"glm-?5\.3-flash|gemma-?[34]|deepseek-?v4\.1|qwen3|kimi-k3|vision|-vl\b", re.I)


def supports_vision(provider: str, model: str) -> bool:
    """Best guess whether ``model`` accepts images. Config ``llm.vision_input`` overrides."""
    from incanta.config import get_config

    forced = get_config().get("llm.vision_input", "auto")
    if isinstance(forced, bool):
        return forced
    return bool(_VISION_HINT.search(model))
