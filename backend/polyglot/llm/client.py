"""Tiered LLM access over Nebius Token Factory (OpenAI-compatible API).

FAST, BALANCED and DEEP are set by LLM_FAST, LLM_BALANCED and LLM_DEEP. Two tiers may share a model.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from polyglot.config import Settings


class Tier(str, Enum):
    FAST = "fast"
    BALANCED = "balanced"
    DEEP = "deep"


ESCALATE = {Tier.FAST: Tier.BALANCED, Tier.BALANCED: Tier.DEEP, Tier.DEEP: Tier.DEEP}
TIER_BY_RISK = {"low": Tier.FAST, "medium": Tier.BALANCED, "high": Tier.DEEP}


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    by_tier: dict[str, int] = field(default_factory=dict)

    def add(self, tier: Tier, prompt: int, completion: int) -> None:
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.calls += 1
        self.by_tier[tier.value] = self.by_tier.get(tier.value, 0) + 1


class LLM(Protocol):
    usage: Usage

    async def complete(
        self, tier: Tier, system: str, user: str, *, json_mode: bool = False, temperature: float = 0.0
    ) -> str: ...


class TokenFactoryLLM:
    def __init__(self, settings: Settings):
        from openai import AsyncOpenAI

        base = settings.nebius_base_url.rstrip("/") + "/"
        self._client = AsyncOpenAI(base_url=base, api_key=settings.nebius_api_key)
        self._models = {
            Tier.FAST: settings.model_fast,
            Tier.BALANCED: settings.model_balanced,
            Tier.DEEP: settings.model_deep,
        }
        self.usage = Usage()

    async def complete(self, tier, system, user, *, json_mode=False, temperature=0.0) -> str:
        kwargs = dict(
            model=self._models[tier],
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=temperature,
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                try:
                    if json_mode:
                        resp = await self._client.chat.completions.create(
                            response_format={"type": "json_object"}, **kwargs
                        )
                    else:
                        resp = await self._client.chat.completions.create(**kwargs)
                except Exception:
                    if not json_mode:
                        raise
                    resp = await self._client.chat.completions.create(**kwargs)
                u = resp.usage
                self.usage.add(tier, getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0)
                return resp.choices[0].message.content or ""
            except Exception as e:
                last_err = e
                await asyncio.sleep(2**attempt)
        raise RuntimeError(f"LLM call failed after retries: {last_err}")


# Fences count only at the start of a line, so "/// ```" inside a doc comment does not end the block.
_OPEN = re.compile(r"^[ ]{0,3}```[\w+-]*[ \t]*\r?\n", re.M)
_CLOSE = re.compile(r"^[ ]{0,3}```[ \t]*\r?$", re.M)


def drop_thinking(text: str) -> str:
    """Some models put their reasoning, drafts included, in front of the answer."""
    return text.rpartition("</think>")[2]


def extract_code(text: str) -> str:
    text = drop_thinking(text)
    m = _OPEN.search(text)
    if m:
        text = text[m.end():]
        end = _CLOSE.search(text)
        text = text[: end.start()] if end else text.rstrip().removesuffix("```")
    return text.rstrip("\n") + "\n"


def extract_json(text: str) -> dict:
    """The largest JSON object in the reply; anything around it is ignored."""
    t = drop_thinking(text)
    best: tuple[int, dict] | None = None
    pos = t.find("{")
    while pos != -1:
        try:
            obj, end = json.JSONDecoder().raw_decode(t, pos)
        except ValueError:
            end = pos + 1
        else:
            if best is None or end - pos > best[0]:
                best = (end - pos, obj)
        pos = t.find("{", end)
    if best is None:
        raise ValueError("no valid JSON object found in model output")
    return best[1]
