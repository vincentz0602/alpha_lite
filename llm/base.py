"""Base LLM abstract class — provider-agnostic interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, Optional

import json
import re
import warnings


class BaseLLM(ABC):
    """Abstract base for LLM providers.

    Subclasses implement `_chat_raw()` — the actual API call.
    `chat()` and `chat_json()` are concrete methods with logging + JSON parsing.
    """

    @abstractmethod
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
        """Send prompts, return raw text.  Implement per-provider."""
        ...

    # ── public API ──────────────────────────────────────────────────

    def chat(
        self,
        *,
        system_prompt: str,
        user_message: str,
        model: Optional[str] = None,
        temperature: float = 0.3,
        max_tokens: int = 800,
        response_format: Optional[Dict[str, str]] = None,
    ) -> str:
        """Chat with truncated logging."""
        raw = self._chat_raw(
            system_prompt=system_prompt,
            user_message=user_message,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        truncated = raw[:300].replace("\n", " ")
        tag = getattr(self, "default_model", "?")
        print(f"[LLM] {tag} | {len(raw)} chars | {truncated}{'...' if len(raw) > 300 else ''}")
        return raw

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_message: str,
        model: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 800,
    ) -> Dict[str, Any]:
        """Chat with JSON mode, parse response."""
        raw = self.chat(
            system_prompt=system_prompt,
            user_message=user_message,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
        )

        try:
            result = json.loads(raw)
            print(
                f"[LLM] parsed: signal={result.get('signal', '?')}, "
                f"confidence={result.get('confidence', '?')}, "
                f"reasoning={str(result.get('reasoning', ''))[:120]}"
            )
            return result
        except json.JSONDecodeError:
            pass

        m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", raw)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                pass

        m = re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass

        warnings.warn(f"Could not parse LLM response as JSON: {raw[:200]}...")
        return {"signal": "neutral", "confidence": 50, "reasoning": raw[:200]}
