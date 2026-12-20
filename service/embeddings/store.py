"""Vectors stored next to the text they describe. Deleting the text deletes the vector."""
import array
import hashlib
import math

from service.storage.db import Database, utc_now_iso

try:  # numpy is optional: much faster for large histories, but pure Python works
    import numpy as _np
except ImportError:  # pragma: no cover - depends on the environment
    _np = None


def pack(vector: list[float]) -> bytes:
    return array.array("f", vector).tobytes()


def unpack(blob: bytes) -> list[float]:
    values = array.array("f")
    values.frombytes(bytes(blob))
    return list(values)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def cosine_scores(query: list[float], vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    if _np is not None:
        matrix = _np.asarray(vectors, dtype=_np.float32)
        q = _np.asarray(query, dtype=_np.float32)
        denom = (_np.linalg.norm(matrix, axis=1) * (_np.linalg.norm(q) or 1.0))
        denom[denom == 0] = 1.0
        return (matrix @ q / denom).tolist()
    qn = math.sqrt(sum(x * x for x in query)) or 1.0
    scores = []
    for vec in vectors:
        vn = math.sqrt(sum(x * x for x in vec)) or 1.0
        scores.append(sum(a * b for a, b in zip(query, vec)) / (qn * vn))
    return scores


class EmbeddingStore:
    def __init__(self, db: Database, model: str):
        self.db = db
        self.model = model

    def put(self, *, kind: str, ref_id: str, client_id: str, text: str, vector: list[float]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO embeddings (kind, ref_id, model, client_id, dim, vector, text_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(kind, ref_id, model) DO UPDATE SET
                    vector = excluded.vector, dim = excluded.dim, text_hash = excluded.text_hash,
                    created_at = excluded.created_at
                """,
                (kind, ref_id, self.model, client_id, len(vector), pack(vector), text_hash(text), utc_now_iso()),
            )

    def for_client(self, client_id: str) -> list[dict]:
        """All of one client's vectors, for similarity search."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT kind, ref_id, vector FROM embeddings WHERE client_id = ? AND model = ?",
                (client_id, self.model),
            ).fetchall()
        return [{"kind": r["kind"], "ref_id": r["ref_id"], "vector": unpack(r["vector"])} for r in rows]

    def counts(self) -> dict:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS n FROM embeddings WHERE model = ? GROUP BY kind", (self.model,)
            ).fetchall()
        return {r["kind"]: int(r["n"]) for r in rows}

    def delete_for_text_changes(self) -> int:
        """Drop vectors whose message or record no longer exists (hard deleted) so nothing outlives its text."""
        with self.db.connect() as conn:
            a = conn.execute(
                "DELETE FROM embeddings WHERE kind = 'message' AND ref_id NOT IN (SELECT CAST(id AS TEXT) FROM messages)"
            ).rowcount
            b = conn.execute(
                "DELETE FROM embeddings WHERE kind = 'record' AND ref_id NOT IN "
                "(SELECT record_id FROM memory_records WHERE deleted_at IS NULL)"
            ).rowcount
        return a + b
