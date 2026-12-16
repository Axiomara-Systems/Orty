"""Turn text into vectors. The real embedder talks to Ollama; tests use a deterministic fake."""
import hashlib
import json
import math
import re
from typing import Protocol
from urllib import request

DOC_PREFIX = "search_document: "  # nomic-embed-text expects these task prefixes
QUERY_PREFIX = "search_query: "


class Embedder(Protocol):
    model: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str, timeout_seconds: float = 60.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout_seconds

    def _embed(self, texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": self.model, "input": texts}).encode()
        req = request.Request(
            f"{self.base_url}/api/embed", data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        with request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode())
        vectors = data.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise RuntimeError("embedding service returned an unexpected response")
        return vectors

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._embed([DOC_PREFIX + t for t in texts])

    def embed_query(self, text: str) -> list[float]:
        return self._embed([QUERY_PREFIX + text])[0]


class FakeEmbedder:
    """Bag-of-words hashing vectors: texts sharing words are close. Deterministic, no model needed."""

    model = "fake-bow"
    DIM = 256

    def _vec(self, text: str) -> list[float]:
        vec = [0.0] * self.DIM
        for word in re.findall(r"[a-z0-9']+", text.lower()):
            index = int(hashlib.sha1(word.encode()).hexdigest(), 16) % self.DIM
            vec[index] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)
