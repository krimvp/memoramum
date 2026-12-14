"""Pluggable embedding providers.

Retrieval is hybrid (doc 04 §3) with the lexical leg always on; the vector
leg activates when an embedder is configured. The hash provider is a
deterministic local bag-of-words embedder for development and tests. The
OpenAI-compatible provider is opt-in and shares the same one-method interface.
The write pipeline computes embeddings after its PII actions (doc 06 §4).
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Protocol

from .model_provider import ModelProviderError, OpenAIEndpoint

DIM = 1536  # matches vector(1536) in the doc 02 DDL


class Embedder(Protocol):
    def embed(self, text: str) -> list[float] | None: ...


class NoneEmbedder:
    def embed(self, text: str) -> None:
        return None


class HashEmbedder:
    """Deterministic sparse-ish bag-of-words vector: each token hashes to a
    handful of dimensions. No semantics — overlap-based similarity only."""

    def embed(self, text: str) -> list[float] | None:
        vec = [0.0] * DIM
        tokens = re.findall(r"[a-z0-9]+", text.lower())
        if not tokens:
            return None
        for tok in tokens:
            digest = hashlib.sha256(tok.encode()).digest()
            for i in range(0, 12, 4):
                idx = int.from_bytes(digest[i : i + 3], "big") % DIM
                sign = 1.0 if digest[i + 3] % 2 else -1.0
                vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


class OpenAIEmbedder:
    def __init__(self, endpoint: OpenAIEndpoint):
        self.endpoint = endpoint

    def embed(self, text: str) -> list[float] | None:
        if not text.strip():
            return None
        result = self.endpoint.post("/embeddings", input=text, encoding_format="float")
        data = result.get("data")
        if (not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict)
                or type(data[0].get("index")) is not int or data[0]["index"] != 0):
            raise ModelProviderError("invalid embedding response")
        values = data[0].get("embedding")
        if (not isinstance(values, list) or len(values) != DIM
                or any(type(v) not in (int, float) or not -1e20 <= v <= 1e20 for v in values)):
            raise ModelProviderError("invalid embedding vector")
        vector = [float(v) for v in values]
        # pgvector stores float32. Reject vectors whose norm underflows at that precision.
        if max(map(abs, vector)) < 1e-18:
            raise ModelProviderError("invalid embedding vector norm")
        # Normalize before converting to float32 to keep cosine arithmetic bounded.
        norm = math.hypot(*vector)
        return [v / norm for v in vector]


def make_embedder(name: str) -> Embedder:
    if name == "none":
        return NoneEmbedder()
    if name == "hash":
        return HashEmbedder()
    if name == "openai":
        return OpenAIEmbedder(OpenAIEndpoint.from_env("EMBEDDING"))
    raise ValueError(f"unknown embedder {name!r} (expected 'none', 'hash', or 'openai')")
