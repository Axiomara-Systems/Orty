"""Work queue for Orty's loop. Items say who they came from; the loop claims them one at a time."""
import json
from uuid import uuid4

from service.storage.db import Database, utc_now_iso

STATUSES = ("queued", "claimed", "done", "failed")


class LoopQueueRepository:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _to_payload(row) -> dict:
        data = dict(row)
        data["payload"] = json.loads(data.pop("payload_json") or "{}")
        raw_result = data.pop("result_json", None)
        data["result"] = json.loads(raw_result) if raw_result else None
        return data

    def enqueue(self, *, source: str, kind: str, payload: dict) -> dict:
        item_id = str(uuid4())
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO loop_queue (item_id, source, kind, payload_json, status, created_at)
                VALUES (?, ?, ?, ?, 'queued', ?)
                """,
                (item_id, source, kind, json.dumps(payload), utc_now_iso()),
            )
        return self.get(item_id)

    def get(self, item_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM loop_queue WHERE item_id = ?", (item_id,)).fetchone()
        return self._to_payload(row) if row else None

    def claim_next(self) -> dict | None:
        """Atomically take the oldest queued item. Safe if two loops ever run: only one wins an item."""
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT item_id FROM loop_queue WHERE status = 'queued' ORDER BY created_at, item_id LIMIT 1"
            ).fetchone()
            if not row:
                return None
            result = conn.execute(
                "UPDATE loop_queue SET status = 'claimed', claimed_at = ? WHERE item_id = ? AND status = 'queued'",
                (utc_now_iso(), row["item_id"]),
            )
            if result.rowcount != 1:
                return None
            item_id = row["item_id"]
        return self.get(item_id)

    def complete(self, item_id: str, result: dict) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE loop_queue SET status = 'done', result_json = ?, completed_at = ? WHERE item_id = ?",
                (json.dumps(result), utc_now_iso(), item_id),
            )

    def fail(self, item_id: str, error: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE loop_queue SET status = 'failed', error = ?, completed_at = ? WHERE item_id = ?",
                (error[:2000], utc_now_iso(), item_id),
            )

    def requeue_stale_claims(self, older_than_iso: str) -> int:
        """After a restart: items claimed but never finished go back in the queue."""
        with self.db.connect() as conn:
            result = conn.execute(
                "UPDATE loop_queue SET status = 'queued', claimed_at = NULL WHERE status = 'claimed' AND claimed_at < ?",
                (older_than_iso,),
            )
            return result.rowcount

    def count_open_for_source(self, source: str) -> int:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM loop_queue WHERE source = ? AND status IN ('queued', 'claimed')",
                (source,),
            ).fetchone()
        return int(row["n"])

    def counts(self) -> dict:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM loop_queue GROUP BY status").fetchall()
        return {status: 0 for status in STATUSES} | {row["status"]: int(row["n"]) for row in rows}

    def prune_finished(self, older_than_iso: str) -> int:
        """Housekeeping: finished items older than the cutoff are no longer needed."""
        with self.db.connect() as conn:
            result = conn.execute(
                "DELETE FROM loop_queue WHERE status IN ('done', 'failed') AND completed_at < ?", (older_than_iso,)
            )
            return result.rowcount
