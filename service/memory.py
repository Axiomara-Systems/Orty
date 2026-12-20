import time
from typing import List
from uuid import uuid4

from service.storage.db import Database, build_database


class MemoryStore:
    def __init__(self, db: Database | str | None = None):
        if isinstance(db, Database):
            self.db = db
        else:
            self.db = build_database(db)

    def _connect(self):
        return self.db.connect()

    def ensure_conversation_id(self, conversation_id: str | None) -> str:
        if conversation_id:
            return conversation_id
        return str(uuid4())

    def append_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        client_id: str | None = None,
        turn_id: str | None = None,
        occurred_at: int | None = None,
    ) -> None:
        """Save one message. With a turn_id it is idempotent: the same turn and role is stored once."""
        turn_id = turn_id or f"srv-{uuid4()}"
        occurred_at = occurred_at if occurred_at is not None else int(time.time() * 1000)
        with self._connect() as conn:
            if client_id is not None:
                if conn.execute(
                    "SELECT 1 FROM transcript_tombstones WHERE client_id = ? AND "
                    "((kind = 'turn' AND ref = ?) OR (kind = 'conversation' AND ref = ?))",
                    (client_id, turn_id, conversation_id),
                ).fetchone():
                    return  # the user deleted this; do not bring it back
                if conn.execute(
                    "SELECT 1 FROM messages WHERE client_id = ? AND turn_id = ? AND role = ?",
                    (client_id, turn_id, role),
                ).fetchone():
                    return
            conn.execute(
                'INSERT INTO messages (client_id, conversation_id, role, content, turn_id, occurred_at) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (client_id, conversation_id, role, content, turn_id, occurred_at),
            )

    def get_recent_messages(
        self,
        conversation_id: str,
        limit: int = 10,
        client_id: str | None = None,
    ) -> List[dict[str, str]]:
        with self._connect() as conn:
            if client_id is None:
                rows = conn.execute(
                    '''
                    SELECT role, content
                    FROM messages
                    WHERE conversation_id = ? AND role IN ('user', 'assistant')
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT ?
                    ''',
                    (conversation_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    '''
                    SELECT role, content
                    FROM messages
                    WHERE conversation_id = ? AND client_id = ? AND role IN ('user', 'assistant')
                    ORDER BY occurred_at DESC, id DESC
                    LIMIT ?
                    ''',
                    (conversation_id, client_id, limit),
                ).fetchall()

        return [{"role": row[0], "content": row[1]} for row in reversed(rows)]
