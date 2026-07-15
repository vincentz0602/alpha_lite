"""LLM module — provider-agnostic interface."""

from alpha_lite.llm.base import BaseLLM
from alpha_lite.llm.deepseek import DeepSeekLLM

# ── lazy singleton ──────────────────────────────────────────────────

_llm: "DeepSeekLLM | None" = None


def get_llm() -> DeepSeekLLM:
    """Lazy-singleton: the default DeepSeek instance."""
    global _llm
    if _llm is None:
        _llm = DeepSeekLLM()
    return _llm


def reset_llm() -> None:
    """Reset the singleton (useful for tests)."""
    global _llm
    _llm = None


# ── convenience functions (backward-compat with agents.llm) ─────────

def call_llm(
    *,
    system_prompt: str,
    user_message: str,
    model: str | None = None,
    temperature: float = 0.3,
    max_tokens: int = 800,
    response_format: dict | None = None,
) -> str:
    return get_llm().chat(
        system_prompt=system_prompt,
        user_message=user_message,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format=response_format,
    )


def call_llm_json(
    *,
    system_prompt: str,
    user_message: str,
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int = 800,
) -> dict:
    return get_llm().chat_json(
        system_prompt=system_prompt,
        user_message=user_message,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )


__all__ = [
    "BaseLLM",
    "DeepSeekLLM",
    "call_llm",
    "call_llm_json",
    "get_llm",
    "reset_llm",
]
