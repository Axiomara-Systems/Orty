"""The loop's checkpointed session: what Orty is working on, kept in storage so a restart loses nothing."""
import json

from service.storage.db import Database, utc_now_iso

MAX_EVENTS = 60


class LoopSessionStore:
    def __init__(self, db: Database):
        self.db = db

    def load(self, identity: str) -> dict:
        with self.db.connect() as conn:
            row = conn.execute("SELECT session_json FROM loop_sessions WHERE identity = ?", (identity,)).fetchone()
        return json.loads(row["session_json"]) if row else {"events": []}

    def save(self, identity: str, session: dict) -> None:
        session = {**session, "events": session.get("events", [])[-MAX_EVENTS:]}
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO loop_sessions (identity, session_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(identity) DO UPDATE SET session_json = excluded.session_json, updated_at = excluded.updated_at
                """,
                (identity, json.dumps(session), utc_now_iso()),
            )

    def append(self, identity: str, *, origin: str, role: str, text: str) -> None:
        """Add one event. `origin` says where it came from: operator, client:<id>, loop."""
        session = self.load(identity)
        session.setdefault("events", []).append(
            {"at": utc_now_iso(), "origin": origin, "role": role, "text": text[:4000]}
        )
        self.save(identity, session)
