"""LLM access with token and cost accounting."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

# USD per 1M tokens (input, output). Update when provider pricing changes.
PRICING = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.00, 8.00),
    "text-embedding-3-small": (0.02, 0.0),
}


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    cost_usd: float = 0.0
    priced: bool = True

    def add(self, model: str, prompt: int, completion: int) -> None:
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.calls += 1
        price = PRICING.get(model)
        if price is None:
            self.priced = False
            return
        self.cost_usd += prompt / 1e6 * price[0] + completion / 1e6 * price[1]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMReply:
    content: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw_message: dict | None = None
    tokens: int = 0


class OpenAIChat:
    def __init__(self, api_key: str, model: str):
        from openai import OpenAI

        self.client = OpenAI(api_key=api_key)
        self.model = model
        self.usage = Usage()

    def chat(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False) -> LLMReply:
        kwargs: dict = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            kwargs["tools"] = tools
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        resp = self.client.chat.completions.create(**kwargs)
        u = resp.usage
        self.usage.add(self.model, u.prompt_tokens, u.completion_tokens)
        msg = resp.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(tc.id, tc.function.name, args))
        raw = {"role": "assistant", "content": msg.content}
        if msg.tool_calls:
            raw["tool_calls"] = [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in msg.tool_calls
            ]
        return LLMReply(content=msg.content, tool_calls=calls, raw_message=raw,
                        tokens=u.prompt_tokens + u.completion_tokens)
