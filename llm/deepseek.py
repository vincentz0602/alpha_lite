"""DeepSeek LLM — OpenAI-compatible provider."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from alpha_lite.llm.base import BaseLLM


def _load_deepseek_key() -> str:
    """Read DEEPSEEK_API_KEY from token/deepseek.env."""
    token_paths = [
        Path(__file__).parent.parent / "token" / "deepseek.env",
        Path(__file__).parent.parent / "token" / ".env",
    ]
    for path in token_paths:
        if path.exists():
            content = path.read_text(encoding="utf-8-sig").strip()
            if "=" in content:
                for line in content.splitlines():
                    line = line.strip()
                    if line.startswith("DEEPSEEK_API_KEY="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
                    if line.startswith("sk-"):
                        return line
            if content.startswith("sk-"):
                return content
    return os.environ.get("DEEPSEEK_API_KEY", "")


class DeepSeekLLM(BaseLLM):
    """DeepSeek chat via OpenAI-compatible API.

    Usage:
        llm = DeepSeekLLM()
        result = llm.chat_json(system_prompt="...", user_message="...")
    """

    default_model: str = "deepseek-v4-pro"
    default_base_url: str = "https://api.deepseek.com/v1"

    def __init__(
        self,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        self._model = model or self.default_model
        self._base_url = base_url or self.default_base_url
        self._client: Any = None

    # ── internal ────────────────────────────────────────────────────

    @property
    def _openai_client(self):
        if self._client is None:
            from openai import OpenAI

            api_key = _load_deepseek_key()
            if not api_key:
                raise RuntimeError(
                    "DEEPSEEK_API_KEY not found. "
                    "Add your key to alpha_lite/token/deepseek.env"
                )
            self._client = OpenAI(api_key=api_key, base_url=self._base_url)
        return self._client

    # ── BaseLLM implementation ───────────────────────────────────────

    def _chat_raw(
        self,
        *,
        system_prompt: str,
        user_message: str,
        model: Optional[str] = None,
        temperature: float = 0.3,
        max_tokens: int = 800,
        response_format: Optional[Dict[str, str]] = None,
    ) -> str:
        used_model = model or self._model
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]
        kwargs: Dict[str, Any] = {
            "model": used_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "extra_body": {"thinking": {"type": "disabled"}},
        }
        if response_format:
            kwargs["response_format"] = response_format

        response = self._openai_client.chat.completions.create(**kwargs)
        return response.choices[0].message.content or ""

    def stream_chat_with_reasoning(
        self,
        *,
        system_prompt: str,
        user_message: str,
        model: Optional[str] = None,
        max_tokens: int = 4096,
        reasoning_effort: str = "high",
        json_output: bool = True,
    ) -> Iterator[Dict[str, Any]]:
        """Yield DeepSeek thinking and final-answer deltas as separate events."""
        kwargs: Dict[str, Any] = {
            "model": model or self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            "stream": True,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
            "extra_body": {"thinking": {"type": "enabled"}},
        }
        if json_output:
            kwargs["response_format"] = {"type": "json_object"}
        stream = self._openai_client.chat.completions.create(**kwargs)
        for chunk in stream:
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                usage_data = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
                yield {"type": "usage", "usage": usage_data}
            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            reasoning = getattr(delta, "reasoning_content", None)
            content = getattr(delta, "content", None)
            if reasoning:
                yield {"type": "reasoning", "delta": reasoning}
            if content:
                yield {"type": "content", "delta": content}
            if getattr(choice, "finish_reason", None):
                yield {"type": "finish", "finish_reason": choice.finish_reason}
