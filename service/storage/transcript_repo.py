"""The transcript: every turn of a client's conversations, kept whole on Orty.

Each entry is one message (role user or assistant) with a stable turn_id chosen by the device. A turn_id plus a
role is unique per client, so uploads can be retried freely. Deleting leaves a tombstone so a phone with a stale
upload queue cannot bring deleted history back.
"""
import time
from uuid import uuid4

from service.storage.db import Database, utc_now_iso

ROLES = ("user", "assistant")
MAX_CONTENT_CHARS = 8000
MAX_BATCH = 200
EARLIEST_MS = 1_577_836_800_000  # 2020-01-01: anything older is a clock error, not history
FUTURE_SLACK_MS = 24 * 3600 * 1000


def now_ms() -> int:
    return int(time.time() * 1000)


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class TranscriptRepository:
    def __init__(self, db: Database):
        self.db = db

    # ---- writing ---------------------------------------------------------------------

    def new_turn_id(self) -> str:
        return f"srv-{uuid4()}"

    def _is_deleted(self, conn, client_id: str, turn_id: str, conversation_id: str, occurred_at: int) -> bool:
        rows = conn.execute(
            "SELECT kind, ref, cutoff_ms FROM transcript_tombstones WHERE client_id = ? "
            "AND ((kind = 'turn' AND ref = ?) OR (kind = 'conversation' AND ref = ?) OR kind = 'all')",
            (client_id, turn_id, conversation_id),
        ).fetchall()
        for row in rows:
            if row["kind"] != "all" or occurred_at <= (row["cutoff_ms"] or 0):
                return True
        return False

    def add_turns(self, client_id: str, turns: list[dict]) -> dict:
        """Store turns idempotently. Returns {accepted, duplicates, rejected: [{turn_id, role, reason}]}."""
        if len(turns) > MAX_BATCH:
            raise ValueError(f"at most {MAX_BATCH} turns per upload")
        accepted = duplicates = 0
        rejected: list[dict] = []
        ceiling = now_ms() + FUTURE_SLACK_MS
        with self.db.connect() as conn:
            for turn in turns:
                turn_id = str(turn.get("turn_id", "")).strip()
                role = turn.get("role")
                content = str(turn.get("content", ""))
                conversation_id = str(turn.get("conversation_id", "")).strip()
                occurred_at = turn.get("occurred_at")
                reason = None
                if not turn_id or len(turn_id) > 100:
                    reason = "bad_turn_id"
                elif role not in ROLES:
                    reason = "bad_role"
                elif not content.strip():
                    reason = "empty"
                elif len(content) > MAX_CONTENT_CHARS:
                    reason = "too_long"
                elif not conversation_id or len(conversation_id) > 100:
                    reason = "bad_conversation_id"
                elif not isinstance(occurred_at, int) or not (EARLIEST_MS <= occurred_at <= ceiling):
                    reason = "bad_time"
                elif self._is_deleted(conn, client_id, turn_id, conversation_id, occurred_at):
                    reason = "deleted"
                if reason:
                    rejected.append({"turn_id": turn_id, "role": role, "reason": reason})
                    continue
                existing = conn.execute(
                    "SELECT id, content, conversation_id, occurred_at FROM messages "
                    "WHERE client_id = ? AND turn_id = ? AND role = ?",
                    (client_id, turn_id, role),
                ).fetchone()
                if existing:
                    # The device's record of a turn is the true one. An escalated chat may have stored the turn
                    # first, under the same id but with the prompt Orty was sent; make it match the device.
                    if (existing["content"], existing["conversation_id"], existing["occurred_at"]) != (
                        content, conversation_id, occurred_at
                    ):
                        conn.execute(
                            "UPDATE messages SET content = ?, conversation_id = ?, occurred_at = ? WHERE id = ?",
                            (content, conversation_id, occurred_at, existing["id"]),
                        )
                        conn.execute(
                            "DELETE FROM embeddings WHERE client_id = ? AND kind = 'message' AND ref_id = ?",
                            (client_id, str(existing["id"])),
                        )
                    duplicates += 1
                    continue
                conn.execute(
                    "INSERT INTO messages (client_id, conversation_id, role, content, turn_id, occurred_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (client_id, conversation_id, role, content, turn_id, occurred_at),
                )
                accepted += 1
        return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected}

    def activity(self) -> dict[str, dict]:
        """Counts only, per client: how much has been said and when. Never any content, so the admin chat
        can see that a client is active without reading what it said."""
        now = now_ms()
        day, week = now - 86_400_000, now - 7 * 86_400_000
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT client_id, COUNT(DISTINCT turn_id) AS turns, COUNT(DISTINCT conversation_id) AS conversations, "
                "MIN(occurred_at) AS first_at, MAX(occurred_at) AS last_at "
                "FROM messages WHERE client_id IS NOT NULL AND role IN ('user', 'assistant') GROUP BY client_id"
            ).fetchall()
            recent = {
                (r["client_id"], r["span"]): r["turns"]
                for r in conn.execute(
                    "SELECT client_id, 'day' AS span, COUNT(DISTINCT turn_id) AS turns FROM messages "
                    "WHERE client_id IS NOT NULL AND role IN ('user', 'assistant') AND occurred_at >= ? GROUP BY client_id "
                    "UNION ALL SELECT client_id, 'week', COUNT(DISTINCT turn_id) FROM messages "
                    "WHERE client_id IS NOT NULL AND role IN ('user', 'assistant') AND occurred_at >= ? GROUP BY client_id",
                    (day, week),
                ).fetchall()
            }
        return {
            r["client_id"]: {
                "turns": r["turns"], "conversations": r["conversations"],
                "first_at": r["first_at"], "last_at": r["last_at"],
                "turns_24h": recent.get((r["client_id"], "day"), 0),
                "turns_7d": recent.get((r["client_id"], "week"), 0),
            }
            for r in rows
        }

    # ---- reading ---------------------------------------------------------------------

    @staticmethod
    def _entry(row) -> dict:
        return {
            "turn_id": row["turn_id"],
            "conversation_id": row["conversation_id"],
            "role": row["role"],
            "content": row["content"],
            "occurred_at": row["occurred_at"],
        }

    def search(
        self,
        client_id: str,
        *,
        conversation_id: str | None = None,
        text: str | None = None,
        since: int | None = None,
        until: int | None = None,
        before: int | None = None,
        limit: int = 50,
    ) -> dict:
        """Newest first. `before` (a timestamp) pages backward; next_before is set when more exist."""
        limit = max(1, min(int(limit), 200))
        clauses = ["client_id = ?"]
        params: list = [client_id]
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if text:
            clauses.append("LOWER(content) LIKE ? ESCAPE '\\'")
            params.append(f"%{_like_escape(text.lower())}%")
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("occurred_at <= ?")
            params.append(until)
        if before is not None:
            clauses.append("occurred_at < ?")
            params.append(before)
        query = (
            "SELECT turn_id, conversation_id, role, content, occurred_at FROM messages WHERE "
            + " AND ".join(clauses)
            + " ORDER BY occurred_at DESC, id DESC LIMIT ?"
        )
        with self.db.connect() as conn:
            rows = conn.execute(query, (*params, limit + 1)).fetchall()
        entries = [self._entry(r) for r in rows[:limit]]
        more = len(rows) > limit
        return {"turns": entries, "next_before": entries[-1]["occurred_at"] if more and entries else None}

    def around(self, client_id: str, turn_id: str, before: int = 5, after: int = 5) -> list[dict] | None:
        """The turns around one turn in the same conversation, oldest first. None if the turn is unknown."""
        before = max(0, min(int(before), 50))
        after = max(0, min(int(after), 50))
        with self.db.connect() as conn:
            anchor = conn.execute(
                "SELECT conversation_id, occurred_at, id FROM messages WHERE client_id = ? AND turn_id = ? "
                "ORDER BY id LIMIT 1",
                (client_id, turn_id),
            ).fetchone()
            if not anchor:
                return None
            earlier = conn.execute(
                "SELECT turn_id, conversation_id, role, content, occurred_at, id FROM messages "
                "WHERE client_id = ? AND conversation_id = ? AND turn_id <> ? "
                "AND (occurred_at < ? OR (occurred_at = ? AND id < ?)) "
                "ORDER BY occurred_at DESC, id DESC LIMIT ?",
                (client_id, anchor["conversation_id"], turn_id, anchor["occurred_at"], anchor["occurred_at"], anchor["id"], before * 4 + 4),
            ).fetchall()
            same_and_later = conn.execute(
                "SELECT turn_id, conversation_id, role, content, occurred_at, id FROM messages "
                "WHERE client_id = ? AND conversation_id = ? AND (turn_id = ? OR occurred_at > ? "
                "OR (occurred_at = ? AND id > ?)) ORDER BY occurred_at, id LIMIT ?",
                (client_id, anchor["conversation_id"], turn_id, anchor["occurred_at"], anchor["occurred_at"], anchor["id"], after * 4 + 8),
            ).fetchall()

        def first_turns(rows, count):
            """Keep whole turns, in order, until `count` distinct turn ids have been seen."""
            seen: list[str] = []
            kept = []
            for row in rows:
                if row["turn_id"] not in seen:
                    if len(seen) >= count:
                        continue
                    seen.append(row["turn_id"])
                kept.append(row)
            return kept

        earlier_kept = list(reversed(first_turns(earlier, before)))
        later_kept = first_turns([r for r in same_and_later if r["turn_id"] != turn_id], after)
        anchor_rows = [r for r in same_and_later if r["turn_id"] == turn_id]
        return [self._entry(r) for r in earlier_kept + anchor_rows + later_kept]

    def conversations(self, client_id: str, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT conversation_id, MIN(occurred_at) AS first_at, MAX(occurred_at) AS last_at, COUNT(*) AS n "
                "FROM messages WHERE client_id = ? GROUP BY conversation_id ORDER BY last_at DESC LIMIT ?",
                (client_id, limit),
            ).fetchall()
        return [
            {"conversation_id": r["conversation_id"], "first_at": r["first_at"], "last_at": r["last_at"], "messages": r["n"]}
            for r in rows
        ]

    # ---- deleting ---------------------------------------------------------------------

    def _tombstone(self, conn, client_id: str, kind: str, ref: str, cutoff_ms: int | None = None) -> None:
        conn.execute(
            "INSERT INTO transcript_tombstones (client_id, kind, ref, cutoff_ms, deleted_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(client_id, kind, ref) DO UPDATE SET cutoff_ms = excluded.cutoff_ms, deleted_at = excluded.deleted_at",
            (client_id, kind, ref, cutoff_ms, utc_now_iso()),
        )

    @staticmethod
    def _drop_vectors(conn, client_id: str, where: str, params: tuple) -> None:
        conn.execute(
            "DELETE FROM embeddings WHERE client_id = ? AND kind = 'message' AND ref_id IN "
            f"(SELECT CAST(id AS TEXT) FROM messages WHERE client_id = ? AND {where})",
            (client_id, client_id, *params),
        )

    def delete_turn(self, client_id: str, turn_id: str) -> int:
        with self.db.connect() as conn:
            self._drop_vectors(conn, client_id, "turn_id = ?", (turn_id,))
            result = conn.execute("DELETE FROM messages WHERE client_id = ? AND turn_id = ?", (client_id, turn_id))
            self._tombstone(conn, client_id, "turn", turn_id)
            return result.rowcount

    def delete_conversation(self, client_id: str, conversation_id: str) -> int:
        with self.db.connect() as conn:
            self._drop_vectors(conn, client_id, "conversation_id = ?", (conversation_id,))
            result = conn.execute(
                "DELETE FROM messages WHERE client_id = ? AND conversation_id = ?", (client_id, conversation_id)
            )
            self._tombstone(conn, client_id, "conversation", conversation_id)
            return result.rowcount

    def delete_all(self, client_id: str) -> int:
        """Everything up to now. Turns that happened later (new conversation afterwards) are still accepted."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM embeddings WHERE client_id = ?", (client_id,))
            result = conn.execute("DELETE FROM messages WHERE client_id = ?", (client_id,))
            self._tombstone(conn, client_id, "all", "*", cutoff_ms=now_ms())
            return result.rowcount
