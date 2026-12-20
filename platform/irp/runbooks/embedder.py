"""OpenAI embeddings for runbook retrieval."""

from __future__ import annotations

import math

from irp.db import EMBEDDING_DIM


class OpenAIEmbedder:
    def __init__(self, api_key: str, model: str):
        from openai import OpenAI

        self.client = OpenAI(api_key=api_key)
        self.name = model
        self.tokens_used = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        resp = self.client.embeddings.create(model=self.name, input=texts, dimensions=EMBEDDING_DIM)
        self.tokens_used += resp.usage.total_tokens
        return [d.embedding for d in resp.data]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)
