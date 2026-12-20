"""Background indexer: embeds transcript turns and memory records that have no vector yet (including old history).

Embedding never happens on a request path. If the embedding service is down, the indexer backs off and retries;
nothing else is affected.
"""
import asyncio
import logging

from service.embeddings.store import EmbeddingStore

logger = logging.getLogger("orty.embeddings")

BATCH = 32
MAX_CHARS = 2000


def record_text(row) -> str:
    return " ".join(part for part in (row["summary"], row["content"]) if part)[:MAX_CHARS]


class EmbeddingIndexer:
    def __init__(self, *, db, store: EmbeddingStore, embedder, idle_seconds: float = 5.0, backoff_seconds: float = 60.0):
        self.db = db
        self.store = store
        self.embedder = embedder
        self.idle_seconds = idle_seconds
        self.backoff_seconds = backoff_seconds
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.last_error: str | None = None

    # ---- one pass ----------------------------------------------------------------------

    def _pending(self, limit: int) -> list[dict]:
        """Messages and records with no vector for the current model, newest first (recent history matters most)."""
        with self.db.connect() as conn:
            messages = conn.execute(
                "SELECT 'message' AS kind, CAST(m.id AS TEXT) AS ref_id, m.client_id AS client_id, m.content AS text "
                "FROM messages m LEFT JOIN embeddings e ON e.kind = 'message' AND e.ref_id = CAST(m.id AS TEXT) AND e.model = ? "
                "WHERE e.ref_id IS NULL AND m.client_id IS NOT NULL AND m.role IN ('user', 'assistant') ORDER BY m.occurred_at DESC, m.id DESC LIMIT ?",
                (self.store.model, limit),
            ).fetchall()
            records = conn.execute(
                "SELECT 'record' AS kind, r.record_id AS ref_id, r.client_id AS client_id, r.summary AS summary, r.content AS content "
                "FROM memory_records r LEFT JOIN embeddings e ON e.kind = 'record' AND e.ref_id = r.record_id AND e.model = ? "
                "WHERE e.ref_id IS NULL AND r.deleted_at IS NULL ORDER BY r.created_at DESC LIMIT ?",
                (self.store.model, limit),
            ).fetchall()
        items = [
            {"kind": r["kind"], "ref_id": r["ref_id"], "client_id": r["client_id"], "text": (r["text"] or "")[:MAX_CHARS]}
            for r in messages
        ] + [
            {"kind": r["kind"], "ref_id": r["ref_id"], "client_id": r["client_id"], "text": record_text(r)}
            for r in records
        ]
        return [i for i in items if i["text"].strip()][:limit]

    def index_batch(self, limit: int = BATCH) -> int:
        """Embed up to `limit` pending items. Returns how many were stored. Raises if the embedder fails."""
        pending = self._pending(limit)
        if not pending:
            return 0
        vectors = self.embedder.embed_documents([i["text"] for i in pending])
        for item, vector in zip(pending, vectors):
            self.store.put(kind=item["kind"], ref_id=item["ref_id"], client_id=item["client_id"],
                           text=item["text"], vector=vector)
        return len(pending)

    def pending_count(self) -> int:
        with self.db.connect() as conn:
            n = conn.execute(
                "SELECT (SELECT COUNT(*) FROM messages m LEFT JOIN embeddings e ON e.kind = 'message' AND "
                "e.ref_id = CAST(m.id AS TEXT) AND e.model = ? WHERE e.ref_id IS NULL AND m.client_id IS NOT NULL AND m.role IN ('user', 'assistant')) + "
                "(SELECT COUNT(*) FROM memory_records r LEFT JOIN embeddings e ON e.kind = 'record' AND "
                "e.ref_id = r.record_id AND e.model = ? WHERE e.ref_id IS NULL AND r.deleted_at IS NULL) AS n",
                (self.store.model, self.store.model),
            ).fetchone()["n"]
        return int(n)

    # ---- loop ----------------------------------------------------------------------------

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="orty-embedding-indexer")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            wait = self.idle_seconds
            try:
                self.store.delete_for_text_changes()
                done = await asyncio.to_thread(self.index_batch)
                self.last_error = None
                if done:
                    wait = 0.05  # more may be waiting (backfill): keep going without a long pause
            except Exception as exc:  # embedding service down or a bad row: back off, never crash
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("embedding indexer paused: %s", self.last_error)
                wait = self.backoff_seconds
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    def status(self) -> dict:
        return {"running": bool(self._task and not self._task.done()), "model": self.store.model,
                "pending": self.pending_count(), "indexed": self.store.counts(), "last_error": self.last_error}
