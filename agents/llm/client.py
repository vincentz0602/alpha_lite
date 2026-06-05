"""DeepSeek LLM client — OpenAI-compatible wrapper.

Reads DEEPSEEK_API_KEY from token/deepseek.env.
Model: deepseek-chat (DeepSeek-V3 / latest).

Usage:
    from agents.llm.client import get_client, call_llm

    client = get_client()
    result = call_llm(
        system_prompt="You are Warren Buffett...",
        user_message="Ticker: NVDA\nFacts: {...}",
        response_format={"type": "json_object"},
    )
"""

from __future__ import annotations

import json
import os
import re
import warnings
from pathlib import Path
from typing import Any, Dict, Optional

# ── API key loading ───────────────────────────────────────────────────────

def _load_api_key() -> str:
    """Read DEEPSEEK_API_KEY from token/deepseek.env."""
    token_paths = [
        Path(__file__).parent.parent.parent / "token" / "deepseek.env",
        Path(__file__).parent.parent.parent / "token" / ".env",
    ]
    for path in token_paths:
        if path.exists():
            content = path.read_text(encoding="utf-8-sig").strip()
            # Support both raw key and KEY=value format
            if "=" in content:
                for line in content.splitlines():
                    line = line.strip()
                    if line.startswith("DEEPSEEK_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
                    if line.startswith("sk-"):
                        return line
            if content.startswith("sk-"):
                return content
    # Fallback to env var
    return os.environ.get("DEEPSEEK_API_KEY", "")


# ── Client singleton ──────────────────────────────────────────────────────

_client: Any = None
_api_key: Optional[str] = None
_model: str = "deepseek-chat"
_base_url: str = "https://api.deepseek.com/v1"


def get_client(model: Optional[str] = None, base_url: Optional[str] = None):
    """Lazy-init the OpenAI-compatible DeepSeek client."""
    global _client, _api_key, _model, _base_url
    if _client is None:
        try:
            from openai import OpenAI  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "openai package is required for DeepSeek LLM calls. "
                "Install with: pip install openai"
            ) from exc

        _api_key = _load_api_key()
        if not _api_key:
            raise RuntimeError(
                "DEEPSEEK_API_KEY not found. "
                "Add your key to alpha_lite/token/deepseek.env"
            )
        if model is not None:
            _model = model
        if base_url is not None:
            _base_url = base_url
        _client = OpenAI(api_key=_api_key, base_url=_base_url)
    return _client


def reset_client() -> None:
    """Reset the client singleton (useful for tests)."""
    global _client, _api_key
    _client = None
    _api_key = None


# ── Core LLM call ─────────────────────────────────────────────────────────

def call_llm(
    *,
    system_prompt: str,
    user_message: str,
    model: Optional[str] = None,
    temperature: float = 0.3,
    max_tokens: int = 800,
    response_format: Optional[Dict[str, str]] = None,
) -> str:
    """Send a system + user prompt to DeepSeek and return the text response.

    Args:
        system_prompt: The system message (agent personality / instructions).
        user_message: The user message (data + question).
        model: Override the default model.
        temperature: 0.0-1.0, lower = more deterministic.
        max_tokens: Max tokens in the response.
        response_format: e.g. {"type": "json_object"} for structured output.

    Returns:
        The raw text response from the model.
    """
    client = get_client()
    used_model = model or _model

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]

    kwargs: Dict[str, Any] = {
        "model": used_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if response_format:
        kwargs["response_format"] = response_format

    response = client.chat.completions.create(**kwargs)
    return response.choices[0].message.content or ""


# ── Structured LLM call (JSON extraction) ─────────────────────────────────

def call_llm_json(
    *,
    system_prompt: str,
    user_message: str,
    model: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: int = 800,
) -> Dict[str, Any]:
    """Send a prompt and parse the response as JSON.

    DeepSeek supports native JSON mode (response_format={"type": "json_object"}).
    Falls back to regex extraction if the response isn't pure JSON.
    """
    raw = call_llm(
        system_prompt=system_prompt,
        user_message=user_message,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        response_format={"type": "json_object"},
    )

    # Try direct parse first
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Fallback: extract JSON from markdown code fences or raw text
    # Match ```json ... ``` or ``` ... ```
    match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass

    # Last resort: find the first { ... } block
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    warnings.warn(f"Could not parse LLM response as JSON. Raw: {raw[:200]}...")
    return {"signal": "neutral", "confidence": 50, "reasoning": raw[:200]}
