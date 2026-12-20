"""Notifications for clients. They originate in Orty's loop and are fetched by the client, scoped to that client."""
from uuid import uuid4

from service.storage.db import Database, utc_now_iso

MAX_TITLE = 200
MAX_BODY = 2000


class NotificationRepository:
    def __init__(self, db: Database):
        self.db = db

    def create(self, *, client_id: str, kind: str, title: str, body: str, dedupe_key: str | None = None) -> dict | None:
        """Add a notification. Returns None if one with the same dedupe key already exists for this client."""
        notification_id = str(uuid4())
        with self.db.connect() as conn:
            if dedupe_key is not None:
                exists = conn.execute(
                    "SELECT 1 FROM client_notifications WHERE client_id = ? AND dedupe_key = ?",
                    (client_id, dedupe_key),
                ).fetchone()
                if exists:
                    return None
            conn.execute(
                """
                INSERT INTO client_notifications (notification_id, client_id, kind, title, body, dedupe_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (notification_id, client_id, kind, title[:MAX_TITLE], body[:MAX_BODY], dedupe_key, utc_now_iso()),
            )
        return self.get(client_id, notification_id)

    def exists(self, client_id: str, dedupe_key: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM client_notifications WHERE client_id = ? AND dedupe_key = ?", (client_id, dedupe_key)
            ).fetchone()
        return row is not None

    def get(self, client_id: str, notification_id: str) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM client_notifications WHERE client_id = ? AND notification_id = ?",
                (client_id, notification_id),
            ).fetchone()
        return self._public(row) if row else None

    def list_for_client(self, client_id: str, *, unread_only: bool = True, limit: int = 50) -> list[dict]:
        query = "SELECT * FROM client_notifications WHERE client_id = ?"
        if unread_only:
            query += " AND read_at IS NULL"
        query += " ORDER BY created_at DESC, notification_id LIMIT ?"
        with self.db.connect() as conn:
            rows = conn.execute(query, (client_id, limit)).fetchall()
        return [self._public(row) for row in rows]

    def mark_read(self, client_id: str, notification_id: str) -> bool:
        with self.db.connect() as conn:
            result = conn.execute(
                "UPDATE client_notifications SET read_at = ? WHERE client_id = ? AND notification_id = ? AND read_at IS NULL",
                (utc_now_iso(), client_id, notification_id),
            )
            if result.rowcount:
                return True
            row = conn.execute(
                "SELECT 1 FROM client_notifications WHERE client_id = ? AND notification_id = ?",
                (client_id, notification_id),
            ).fetchone()
        return row is not None  # already read still counts as found

    def prune_read(self, older_than_iso: str) -> int:
        with self.db.connect() as conn:
            result = conn.execute(
                "DELETE FROM client_notifications WHERE read_at IS NOT NULL AND read_at < ?", (older_than_iso,)
            )
            return result.rowcount

    @staticmethod
    def _public(row) -> dict:
        data = dict(row)
        data.pop("dedupe_key", None)
        return data
