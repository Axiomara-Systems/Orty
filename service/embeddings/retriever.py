"""Hybrid recall for escalated chats: semantic similarity + keywords + recency + importance, within a budget.

Scope: only the calling client's own transcript and `user` memory records. If the embedder is unavailable the
retriever falls back to keywords and recency and says so, because a slow recall must never block a reply.
"""
import logging
import math
import re
import time
from dataclasses import dataclass, field

from service.embeddings.store import EmbeddingStore, cosine_scores

logger = logging.getLogger("orty.recall")

DAY_MS = 24 * 3600 * 1000


@dataclass
class RecallWeights:
    similarity: float = 1.0
    recency: float = 0.25
    importance: float = 0.2
    keyword: float = 0.3
    half_life_days: float = 30.0
    min_similarity: float = 0.55  # measured with nomic-embed-text: right matches 0.63-0.80, unrelated up to ~0.50
    duplicate_similarity: float = 0.93  # near-copies of an already chosen item are skipped


@dataclass
class RecallItem:
    kind: str  # "message" | "record"
    ref_id: str
    text: str
    when_ms: int | None
    source: str
    score: float
    detail: dict = field(default_factory=dict)


@dataclass
class RecallResult:
    items: list[RecallItem]
    mode: str  # "semantic" | "keyword_fallback"


def _terms(text: str) -> list[str]:
    stop = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "is", "it", "that", "this", "was", "for", "with", "what", "did", "do", "i", "you", "me", "my", "we", "about", "when", "how"}
    return [w for w in re.findall(r"[a-z0-9']{3,}", text.lower()) if w not in stop]


class HybridRetriever:
    def __init__(self, *, db, store: EmbeddingStore, embedder, weights: RecallWeights | None = None):
        self.db = db
        self.store = store
        self.embedder = embedder
        self.weights = weights or RecallWeights()

    # ---- loading text for ids ---------------------------------------------------------

    def _load_messages(self, client_id: str, ids: list[str] | None = None, limit: int | None = None) -> dict[str, dict]:
        with self.db.connect() as conn:
            if ids is not None:
                if not ids:
                    return {}
                marks = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT CAST(id AS TEXT) AS ref_id, conversation_id, role, content, occurred_at FROM messages "
                    f"WHERE client_id = ? AND role IN ('user', 'assistant') AND CAST(id AS TEXT) IN ({marks})", (client_id, *ids)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT CAST(id AS TEXT) AS ref_id, conversation_id, role, content, occurred_at FROM messages "
                    "WHERE client_id = ? AND role IN ('user', 'assistant') ORDER BY occurred_at DESC, id DESC LIMIT ?", (client_id, limit or 200)).fetchall()
        return {r["ref_id"]: dict(r) for r in rows}

    def _load_records(self, client_id: str, ids: list[str] | None = None, limit: int | None = None) -> dict[str, dict]:
        with self.db.connect() as conn:
            if ids is not None:
                if not ids:
                    return {}
                marks = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT record_id AS ref_id, summary, content, importance, is_pinned, source_created_at, created_at "
                    f"FROM memory_records WHERE client_id = ? AND scope = 'user' AND deleted_at IS NULL "
                    f"AND record_id IN ({marks})", (client_id, *ids)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT record_id AS ref_id, summary, content, importance, is_pinned, source_created_at, created_at "
                    "FROM memory_records WHERE client_id = ? AND scope = 'user' AND deleted_at IS NULL "
                    "ORDER BY created_at DESC LIMIT ?", (client_id, limit or 200)).fetchall()
        return {r["ref_id"]: dict(r) for r in rows}

    # ---- scoring ------------------------------------------------------------------------

    def _recency(self, when_ms: int | None, now_ms: int) -> float:
        if not when_ms:
            return 0.0
        age_days = max(0.0, (now_ms - when_ms) / DAY_MS)
        return math.exp(-math.log(2) * age_days / self.weights.half_life_days)

    @staticmethod
    def _keyword(text: str, terms: list[str]) -> float:
        if not terms:
            return 0.0
        lowered = text.lower()
        return sum(1 for t in terms if t in lowered) / len(terms)

    def retrieve(self, client_id: str, query: str, *, conversation_id: str | None = None,
                 exclude_recent_in_conversation: int = 0, budget_chars: int = 2400, max_items: int = 12,
                 now_ms: int | None = None) -> RecallResult:
        w = self.weights
        now_ms = now_ms or int(time.time() * 1000)
        terms = _terms(query)

        # 1. semantic candidates (fall back to keywords + recency if embeddings are unavailable)
        similarity: dict[tuple[str, str], float] = {}
        vectors: dict[tuple[str, str], list[float]] = {}
        mode = "semantic"
        try:
            query_vec = self.embedder.embed_query(query)
            stored = self.store.for_client(client_id)
            scores = cosine_scores(query_vec, [s["vector"] for s in stored])
            for entry, score in zip(stored, scores):
                key = (entry["kind"], entry["ref_id"])
                vectors[key] = entry["vector"]
                if score >= w.min_similarity:
                    similarity[key] = score
        except Exception as exc:
            mode = "keyword_fallback"
            logger.warning("semantic recall unavailable, using keywords and recency: %s: %s", type(exc).__name__, exc)

        # 2. everything we might include: semantic hits plus keyword/recent items
        msg_pool = self._load_messages(client_id, [k[1] for k in similarity if k[0] == "message"])
        rec_pool = self._load_records(client_id, [k[1] for k in similarity if k[0] == "record"])
        for ref_id, row in self._load_messages(client_id, limit=300).items():
            if self._keyword(row["content"], terms) > 0:
                msg_pool.setdefault(ref_id, row)
        for ref_id, row in self._load_records(client_id, limit=300).items():
            text = " ".join(filter(None, (row["summary"], row["content"])))
            if row["is_pinned"] or self._keyword(text, terms) > 0:
                rec_pool.setdefault(ref_id, row)

        # recent turns of the live conversation are already in the prompt; skip them here
        skip = set()
        if conversation_id and exclude_recent_in_conversation:
            with self.db.connect() as conn:
                rows = conn.execute(
                    "SELECT CAST(id AS TEXT) AS ref_id FROM messages WHERE client_id = ? AND conversation_id = ? "
                    "AND role IN ('user', 'assistant') ORDER BY occurred_at DESC, id DESC LIMIT ?",
                    (client_id, conversation_id, exclude_recent_in_conversation)).fetchall()
            skip = {r["ref_id"] for r in rows}

        candidates: list[RecallItem] = []
        for ref_id, row in msg_pool.items():
            if ref_id in skip:
                continue
            sim = similarity.get(("message", ref_id), 0.0)
            kw = self._keyword(row["content"], terms)
            score = (w.similarity * sim + w.keyword * kw + w.recency * self._recency(row["occurred_at"], now_ms))
            if sim == 0.0 and kw == 0.0:
                continue
            candidates.append(RecallItem("message", ref_id, row["content"], row["occurred_at"],
                                         f"{row['role']} in conversation {row['conversation_id'][:8]}", score,
                                         {"similarity": round(sim, 3), "keyword": round(kw, 3)}))
        for ref_id, row in rec_pool.items():
            text = " ".join(filter(None, (row["summary"], row["content"])))
            sim = similarity.get(("record", ref_id), 0.0)
            kw = self._keyword(text, terms)
            when = row.get("source_created_at")
            score = (w.similarity * sim + w.keyword * kw + w.importance * float(row["importance"] or 0)
                     + (0.3 if row["is_pinned"] else 0.0) + w.recency * self._recency(when, now_ms))
            if sim == 0.0 and kw == 0.0 and not row["is_pinned"]:
                continue
            candidates.append(RecallItem("record", ref_id, text, when, "saved memory", score,
                                         {"similarity": round(sim, 3), "keyword": round(kw, 3), "pinned": bool(row["is_pinned"])}))

        # 3. choose by score within the budget, skipping near-duplicates of what is already chosen
        candidates.sort(key=lambda c: c.score, reverse=True)
        chosen: list[RecallItem] = []
        used = 0
        for cand in candidates:
            if len(chosen) >= max_items:
                break
            size = len(cand.text)
            if used + size > budget_chars and chosen:
                continue
            vec = vectors.get((cand.kind, cand.ref_id))
            if vec is not None and any(
                (v2 := vectors.get((c.kind, c.ref_id))) is not None
                and cosine_scores(vec, [v2])[0] >= w.duplicate_similarity for c in chosen
            ):
                continue
            chosen.append(cand)
            used += size
        return RecallResult(items=chosen, mode=mode)


def format_recall(result: RecallResult, now_ms: int | None = None) -> str:
    """The text block handed to the model. Each item says when it happened and where it came from."""
    if not result.items:
        return ""
    now_ms = now_ms or int(time.time() * 1000)
    lines = ["Relevant things from earlier (oldest first). Use them only if they help; they may be out of date:"]
    for item in sorted(result.items, key=lambda i: i.when_ms or 0):
        if item.when_ms:
            days = int((now_ms - item.when_ms) / DAY_MS)
            when = "today" if days <= 0 else f"{days} day{'s' if days != 1 else ''} ago"
        else:
            when = "earlier"
        text = item.text.strip().replace("\n", " ")
        lines.append(f"- ({when}, {item.source}) {text[:400]}")
    return "\n".join(lines)
