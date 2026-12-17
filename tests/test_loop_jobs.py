"""The loop's own scheduled work: memory upkeep, bug and bot watching, client notifications, the tool seam."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

from service.api import app
from service.api.deps import ensure_primary_client
from tests.test_orty_loop import make_client, request


def rt():
    return app.state.runtime


def drain(loop, limit=50):
    """Run queued items until none are left."""
    async def go():
        for _ in range(limit):
            if not await loop.run_once():
                return
    asyncio.run(go())


def record(client_id, text, **kwargs):
    return rt().memory_records_repo.create_record(
        client_id=client_id, memory_type="note", content=text, summary=text, tags=[], importance=0.5, source="alfred", **kwargs
    )


def test_memory_upkeep_retires_expired_and_duplicate_records_but_not_pinned_or_synced_ones():
    created, _ = make_client("upkeep-phone")
    cid = created["client_id"]
    record(cid, "same thing")
    newest = record(cid, "same thing")
    pinned_a, pinned_b = record(cid, "pinned thing", is_pinned=True), record(cid, "pinned thing", is_pinned=True)
    expired = record(cid, "old news", expires_at=int(time.time() * 1000) - 1000)
    keeper = record(cid, "still good", expires_at=int(time.time() * 1000) + 3_600_000)
    synced = [record(cid, "synced", external_key=f"k{i}") for i in range(2)]

    result = asyncio.run(rt().orty_loop.handlers["memory_upkeep"]({"payload": {}}))
    assert result["expired"] >= 1 and result["duplicates"] >= 1

    live = {r["record_id"] for r in rt().memory_records_repo.list_records(client_id=cid)}
    assert newest["record_id"] in live and keeper["record_id"] in live
    assert pinned_a["record_id"] in live and pinned_b["record_id"] in live
    assert expired["record_id"] not in live
    assert all(r["record_id"] in live for r in synced)
    assert sum(1 for r in rt().memory_records_repo.list_records(client_id=cid) if r["content"] == "same thing") == 1


def test_bug_and_bot_watch_notify_only_the_owner_once_through_the_loop():
    mine, mine_auth = make_client("watch-owner")
    other, other_auth = make_client("watch-other")
    report = rt().bug_reports_repo.create_report(
        client_id=mine["client_id"], client="watch-owner", source="test", title="Crash on start", summary="s", details="d")
    rt().bug_reports_repo.update_bug_status(report["report_id"], "fixed_verified", "task-1")
    bot = rt().bots_repo.create_bot(mine["client_id"], "code_review", {})
    rt().bots_repo.update_status(bot["bot_id"], "error")

    loop = rt().orty_loop
    for kind in ("bug_watch", "bot_watch"):
        loop.queue.enqueue(source=f"loop:{kind}", kind=kind, payload={})
    drain(loop)  # the watches run, then the notify_client items they queued

    got = request("GET", "/v1/notifications", headers=mine_auth).json()["notifications"]
    kinds = sorted(n["kind"] for n in got)
    assert kinds == ["bot", "bug_report"]
    assert any("Crash on start" in n["body"] for n in got)
    assert request("GET", "/v1/notifications", headers=other_auth).json()["notifications"] == []

    # a second pass does not repeat them
    for kind in ("bug_watch", "bot_watch"):
        loop.queue.enqueue(source=f"loop:{kind}", kind=kind, payload={})
    drain(loop)
    assert len(request("GET", "/v1/notifications", headers=mine_auth).json()["notifications"]) == 2

    # read marks it; someone else cannot touch it
    note_id = got[0]["notification_id"]
    assert request("POST", f"/v1/notifications/{note_id}/read", headers=other_auth).status_code == 404
    assert request("POST", f"/v1/notifications/{note_id}/read", headers=mine_auth).status_code == 200
    assert len(request("GET", "/v1/notifications", headers=mine_auth).json()["notifications"]) == 1
    assert len(request("GET", "/v1/notifications?unread_only=false", headers=mine_auth).json()["notifications"]) == 2


def test_the_scheduler_starts_each_job_once_per_interval_and_remembers_across_restarts():
    ensure_primary_client(None)
    loop = rt().orty_loop
    for table in ("loop_queue", "loop_schedule"):
        with rt().db.connect() as conn:
            conn.execute(f"DELETE FROM {table}")
    now = datetime.now(timezone.utc)
    first = loop.enqueue_due_jobs(now)
    assert set(first) == set(loop.schedule)
    assert loop.enqueue_due_jobs(now) == []  # already queued
    drain(loop)
    assert loop.enqueue_due_jobs(now + timedelta(seconds=10)) == []  # ran just now
    later = loop.enqueue_due_jobs(now + timedelta(seconds=max(loop.schedule.values()) + 1))
    assert set(later) == set(loop.schedule)
    drain(loop)
    assert "memory_upkeep" in loop.status()["schedule"]
    assert loop.status()["schedule"]["memory_upkeep"]["last_run"]


def test_use_tool_is_only_for_orty_himself_and_says_plainly_when_no_provider_is_set():
    created, _ = make_client("tool-asker")
    ensure_primary_client(None)
    loop = rt().orty_loop
    q = loop.queue
    from_client = q.enqueue(source=f"client:{created['client_id']}", kind="use_tool",
                            payload={"server": "s", "tool": "t", "arguments": {}})
    own = q.enqueue(source="loop", kind="use_tool", payload={"server": "s", "tool": "t", "arguments": {}})
    drain(loop)
    assert q.get(from_client["item_id"])["status"] == "failed"
    assert "only Orty himself" in q.get(from_client["item_id"])["error"]
    assert q.get(own["item_id"])["status"] == "failed"
    assert "No MCP tool provider" in q.get(own["item_id"])["error"]

    class Fake:
        name = "fake"
        async def list_tools(self): return []
        async def call_tool(self, server, tool, arguments): return {"ok": [server, tool]}

    loop.tools = Fake()
    try:
        ok = q.enqueue(source="operator", kind="use_tool", payload={"server": "files", "tool": "read", "arguments": {}})
        drain(loop)
        assert q.get(ok["item_id"])["result"] == {"result": {"ok": ["files", "read"]}}
    finally:
        from service.loop.tools import NullToolProvider
        loop.tools = NullToolProvider()
