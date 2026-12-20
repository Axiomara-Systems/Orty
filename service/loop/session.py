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


class LoopScheduleStore:
    """When each scheduled job last ran, so a restart does not re-run everything at once."""

    def __init__(self, db: Database):
        self.db = db

    def last_run(self, job: str):
        from datetime import datetime, timezone

        with self.db.connect() as conn:
            row = conn.execute("SELECT last_run_at FROM loop_schedule WHERE job = ?", (job,)).fetchone()
        if not row:
            return None
        parsed = datetime.fromisoformat(row["last_run_at"])
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def mark_started(self, job: str, when) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO loop_schedule (job, last_run_at) VALUES (?, ?)
                ON CONFLICT(job) DO UPDATE SET last_run_at = excluded.last_run_at
                """,
                (job, when.isoformat()),
            )

    def record_result(self, job: str, result: dict) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE loop_schedule SET last_result_json = ? WHERE job = ?", (json.dumps(result), job))
