"""Orty's own loop: runs as his identity (the primary client) whether or not anyone is connected.

Work arrives through a queue. Each item says where it came from. Client chats are request driven and never
attach to the loop; a client reaches it only by an explicit `ask_orty` item, which Orty answers as himself.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from service.ai import ChatRequestContext
from service.loop.tools import LoopToolProvider, NullToolProvider

logger = logging.getLogger("orty.loop")

ASK_ORTY = "ask_orty"
USE_TOOL = "use_tool"
OWN_SOURCES = ("loop", "operator")  # only Orty himself may have the loop call an outside tool
MAX_RELEASED_RECORDS = 8


class OrtyLoop:
    def __init__(
        self,
        *,
        queue,
        sessions,
        clients_repo,
        memory_records_repo,
        ai_service,
        poll_seconds: float = 2.0,
        schedule_store=None,
        schedule: dict[str, float] | None = None,
        handlers: dict | None = None,
        tool_provider: LoopToolProvider | None = None,
    ):
        self.queue = queue
        self.sessions = sessions
        self.clients_repo = clients_repo
        self.memory_records_repo = memory_records_repo
        self.ai_service = ai_service
        self.poll_seconds = poll_seconds
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.last_wake: str | None = None
        self.schedule_store = schedule_store  # remembers when each job last ran, across restarts
        self.schedule = {kind: float(every) for kind, every in (schedule or {}).items() if float(every) > 0}
        self.handlers: dict = {ASK_ORTY: self._handle_ask_orty, USE_TOOL: self._handle_use_tool, **(handlers or {})}
        self.tools: LoopToolProvider = tool_provider or NullToolProvider()

    # ---- lifecycle ---------------------------------------------------------------

    def identity(self) -> dict:
        """Orty's own identity is the primary client."""
        primary = self.clients_repo.get_primary_client()
        if not primary:
            raise RuntimeError("Orty has no primary client yet")
        return primary

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        stale_before = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        requeued = self.queue.requeue_stale_claims(stale_before)
        if requeued:
            logger.info("loop.requeued_stale_items count=%d", requeued)
        self._task = asyncio.create_task(self._run(), name="orty-loop")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        logger.info("loop.started")
        while not self._stop.is_set():
            try:
                self.enqueue_due_jobs()
                worked = await self.run_once()
            except Exception:  # the loop must outlive any one bad item
                logger.exception("loop.iteration_failed")
                worked = False
            if not worked:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.poll_seconds)
                except asyncio.TimeoutError:
                    pass
        logger.info("loop.stopped")

    # ---- one wake-up ---------------------------------------------------------------

    async def run_once(self) -> bool:
        """Handle one queued item. Returns True if there was one."""
        item = self.queue.claim_next()
        self.last_wake = datetime.now(timezone.utc).isoformat()
        if item is None:
            return False
        try:
            handler = self.handlers.get(item["kind"])
            if handler is None:
                raise ValueError(f"unknown loop item kind: {item['kind']}")
            result = await handler(item)
            self.queue.complete(item["item_id"], result)
            if item["kind"] in self.schedule:
                self.schedule_store.record_result(item["kind"], result)
        except Exception as exc:
            logger.exception("loop.item_failed item=%s kind=%s", item["item_id"], item["kind"])
            self.queue.fail(item["item_id"], f"{type(exc).__name__}: {exc}")
        return True

    # ---- scheduled work ----------------------------------------------------------------

    def enqueue_due_jobs(self, now: datetime | None = None) -> list[str]:
        """Start any scheduled job whose interval has passed, unless one is already waiting or running."""
        if not self.schedule or self.schedule_store is None:
            return []
        now = now or datetime.now(timezone.utc)
        started = []
        for kind, every in self.schedule.items():
            source = f"loop:{kind}"
            if self.queue.count_open_for_source(source):
                continue
            last = self.schedule_store.last_run(kind)
            if last is not None and (now - last).total_seconds() < every:
                continue
            self.schedule_store.mark_started(kind, now)
            self.queue.enqueue(source=source, kind=kind, payload={})
            started.append(kind)
        return started

    # ---- use_tool (MCP) -----------------------------------------------------------------

    async def _handle_use_tool(self, item: dict) -> dict:
        if item["source"] not in OWN_SOURCES:
            raise ValueError("only Orty himself can have the loop call a tool")
        payload = item["payload"]
        result = await self.tools.call_tool(
            str(payload["server"]), str(payload["tool"]), dict(payload.get("arguments") or {})
        )
        identity = self.identity()["client_id"]
        self.sessions.append(identity, origin="loop", role="tool", text=f"{payload['server']}.{payload['tool']} -> {str(result)[:1500]}")
        return {"result": result}

    # ---- ask_orty -----------------------------------------------------------------

    async def _handle_ask_orty(self, item: dict) -> dict:
        source = item["source"]  # "client:<client_id>"
        if not source.startswith("client:"):
            raise ValueError("ask_orty items must come from a client")
        client_id = source.split(":", 1)[1]
        client = self.clients_repo.get_client(client_id)
        if not client:
            raise ValueError("unknown client")
        question = str(item["payload"].get("message", "")).strip()
        if not question:
            raise ValueError("empty message")

        orty = self.identity()
        self.sessions.append(orty["client_id"], origin=source, role="client", text=question)

        # First release policy: Orty may draw only on this client's own user records.
        released = self.memory_records_repo.list_records(client_id=client_id, limit=MAX_RELEASED_RECORDS)
        released_text = "\n".join(f"- {r.get('summary') or r.get('content', '')}" for r in released) or "(none)"
        client_name = client.get("name") or client_id[:8]

        prompt = (
            f"The client '{client_name}' is asking you, Orty, directly. Answer as Orty, in your own voice. "
            "You may use only the context listed below; do not describe or hint at anything else you know.\n\n"
            f"Context about this client (their own saved memories):\n{released_text}\n\n"
            f"Their message:\n{question}"
        )
        history = [
            {"role": "user" if e["role"] == "client" else "assistant", "content": e["text"]}
            for e in self.sessions.load(orty["client_id"]).get("events", [])[-6:-1]
            if e["origin"] == source
        ]
        # Not an admin context: the answer goes to a client, so admin-only system awareness stays out.
        answer = await self.ai_service.generate(
            prompt,
            history=history,
            request_context=ChatRequestContext(
                channel="orty_loop",
                conversation_id=None,
                auth_method="loop",
                current_client={**orty, "is_admin": False},
                requested_client_name=client_name,
                assistant_name="Orty",
            ),
        )
        answer = (answer or "").strip()
        self.sessions.append(orty["client_id"], origin="loop", role="orty", text=answer)

        # Both sides remember the exchange, each from its own point of view.
        self.memory_records_repo.create_record(
            client_id=orty["client_id"],
            memory_type="ask_orty_exchange",
            content=f"{client_name} asked me: {question}\nI answered: {answer}",
            summary=f"Answered {client_name}'s question: {question[:80]}",
            tags=["ask_orty", source],
            importance=0.4,
            source="ask_orty",
            scope="operational",
            owner=source,
        )
        self.memory_records_repo.create_record(
            client_id=client_id,
            memory_type="ask_orty_exchange",
            content=f"I asked Orty: {question}\nOrty answered: {answer}",
            summary=f"Asked Orty: {question[:80]}",
            tags=["ask_orty"],
            importance=0.4,
            source="ask_orty",
            scope="user",
        )
        return {"answer": answer, "released": ["client_user_records"], "released_count": len(released)}

    # ---- operator attachment ---------------------------------------------------------

    def note_operator_exchange(self, message: str, reply: str) -> None:
        """The admin chat is attached to the loop: its exchanges become part of the loop's session."""
        identity = self.identity()["client_id"]
        self.sessions.append(identity, origin="operator", role="operator", text=message)
        self.sessions.append(identity, origin="loop", role="orty", text=reply)

    def status(self) -> dict[str, Any]:
        identity = self.identity()["client_id"]
        events = self.sessions.load(identity).get("events", [])
        return {
            "running": bool(self._task and not self._task.done()),
            "last_wake": self.last_wake,
            "queue": self.queue.counts(),
            "schedule": {
                kind: {
                    "every_seconds": every,
                    "last_run": (self.schedule_store.last_run(kind).isoformat() if self.schedule_store and self.schedule_store.last_run(kind) else None),
                }
                for kind, every in self.schedule.items()
            },
            "tools": self.tools.name,
            "recent_events": events[-10:],
        }
