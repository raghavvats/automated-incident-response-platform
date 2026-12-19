"""Embedding providers: OpenAI when configured, otherwise a local feature-hashing embedder."""

from __future__ import annotations

import hashlib
import math
import re

from irp.db import EMBEDDING_DIM

STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "be", "with", "that",
    "this", "it", "as", "at", "by", "from", "if", "then", "when", "check", "use", "can", "not", "any",
}
WORD_RE = re.compile(r"[a-z0-9_]+")


class HashingEmbedder:
    """Deterministic lexical embedding (hashed unigrams + bigrams). Offline fallback only;
    it captures term overlap, not semantics."""

    name = "hashing-v1"

    def __init__(self, dim: int = EMBEDDING_DIM):
        self.dim = dim

    def _features(self, text: str) -> list[str]:
        words = [w for w in WORD_RE.findall(text.lower()) if w not in STOPWORDS and len(w) > 1]
        feats = list(words)
        feats += [f"{a} {b}" for a, b in zip(words, words[1:])]
        for w in words:
            feats += w.split("_") if "_" in w else []
        return feats

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            counts: dict[int, float] = {}
            for f in self._features(text):
                h = int(hashlib.md5(f.encode()).hexdigest(), 16)
                idx, sign = h % self.dim, 1.0 if (h >> 64) & 1 else -1.0
                counts[idx] = counts.get(idx, 0.0) + sign
            vec = [0.0] * self.dim
            for idx, c in counts.items():
                vec[idx] = math.copysign(1 + math.log(abs(c)), c) if c else 0.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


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


def get_embedder(settings) -> HashingEmbedder | OpenAIEmbedder:
    if settings.use_openai and settings.openai_api_key:
        return OpenAIEmbedder(settings.openai_api_key, settings.embedding_model)
    return HashingEmbedder()


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)
