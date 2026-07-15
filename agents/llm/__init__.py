"""LLM module — re-exports from alpha_lite.llm (backward compat)."""

from alpha_lite.llm import (
    BaseLLM,
    DeepSeekLLM,
    call_llm,
    call_llm_json,
    get_llm,
    reset_llm,
)

__all__ = [
    "BaseLLM",
    "DeepSeekLLM",
    "call_llm",
    "call_llm_json",
    "get_llm",
    "reset_llm",
]
