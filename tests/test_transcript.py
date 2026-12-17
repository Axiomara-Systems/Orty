import asyncio
import sqlite3
import time

import httpx

from service.api import app
from service.config import settings


async def _request(method: str, path: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, **kwargs)


def request(method: str, path: str, **kwargs) -> httpx.Response:
    return asyncio.run(_request(method, path, **kwargs))


def make_client(name: str) -> dict:
    created = request("POST", "/v1/clients", json={"name": name}, headers={"x-orty-secret": settings.ORTY_SHARED_SECRET}).json()
    token = request("POST", "/v1/auth/token", json={"client_id": created["client_id"], "client_token": created["client_token"]}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


T0 = int(time.time() * 1000) - 3_600_000


def turn(n: int, role: str = "user", conv: str = "c1", text: str | None = None, at: int | None = None) -> dict:
    return {"turn_id": f"t{n}", "conversation_id": conv, "role": role,
            "content": text or f"{role} message {n}", "occurred_at": at if at is not None else T0 + n * 1000}


def upload(auth, turns):
    return request("POST", "/v1/transcript/turns", json={"turns": turns}, headers=auth)


def test_upload_is_idempotent_and_reports_rejections():
    auth = make_client("a")
    first = upload(auth, [turn(1), turn(1, "assistant"), turn(2)]).json()
    assert first == {"accepted": 3, "duplicates": 0, "rejected": []}
    again = upload(auth, [turn(1), turn(2), turn(3)]).json()
    assert again["accepted"] == 1 and again["duplicates"] == 2

    bad = upload(auth, [
        turn(10, "system"), turn(11, text="   "), turn(12, text="x" * 8001),
        turn(13, at=5), turn(14, at=T0 + 10 * 24 * 3600 * 1000 * 100), turn(15, conv=""),
    ])
    # the oversized conversation id is a schema error for the whole request, the rest are per-turn
    assert bad.status_code == 422 or bad.json()["accepted"] == 0
    bad = upload(auth, [turn(10, "system"), turn(11, text="   "), turn(12, text="x" * 8001), turn(13, at=5)]).json()
    assert [r["reason"] for r in bad["rejected"]] == ["bad_role", "empty", "too_long", "bad_time"]


def test_batch_limit_is_enforced():
    auth = make_client("a")
    assert upload(auth, [turn(i) for i in range(201)]).status_code == 422


def test_search_by_conversation_text_time_and_paging():
    auth = make_client("a")
    upload(auth, [turn(i, conv="c1", text=f"line {i} about apples") for i in range(1, 6)]
           + [turn(10, conv="c2", text="100% sure about_the plan")])
    body = request("GET", "/v1/transcript", params={"conversation_id": "c1"}, headers=auth).json()
    assert [t["turn_id"] for t in body["turns"]] == ["t5", "t4", "t3", "t2", "t1"]  # newest first
    assert request("GET", "/v1/transcript", params={"q": "APPLES", "conversation_id": "c2"}, headers=auth).json()["turns"] == []
    # wildcard characters in the search text are matched literally
    hit = request("GET", "/v1/transcript", params={"q": "100%"}, headers=auth).json()["turns"]
    assert [t["turn_id"] for t in hit] == ["t10"]
    assert request("GET", "/v1/transcript", params={"q": "about_the"}, headers=auth).json()["turns"][0]["turn_id"] == "t10"
    assert request("GET", "/v1/transcript", params={"q": "a%e"}, headers=auth).json()["turns"] == []
    ranged = request("GET", "/v1/transcript", params={"since": T0 + 2000, "until": T0 + 3000, "conversation_id": "c1"}, headers=auth).json()
    assert [t["turn_id"] for t in ranged["turns"]] == ["t3", "t2"]
    page1 = request("GET", "/v1/transcript", params={"conversation_id": "c1", "limit": 2}, headers=auth).json()
    assert [t["turn_id"] for t in page1["turns"]] == ["t5", "t4"] and page1["next_before"] == T0 + 4000
    page2 = request("GET", "/v1/transcript", params={"conversation_id": "c1", "limit": 2, "before": page1["next_before"]}, headers=auth).json()
    assert [t["turn_id"] for t in page2["turns"]] == ["t3", "t2"]
    last = request("GET", "/v1/transcript", params={"conversation_id": "c1", "limit": 5}, headers=auth).json()
    assert last["next_before"] is None


def test_around_and_conversations():
    auth = make_client("a")
    upload(auth, [turn(i, conv="c1") for i in range(1, 9)] + [turn(20, conv="c2")])
    around = request("GET", "/v1/transcript/turns/t5/around", params={"before": 2, "after": 2}, headers=auth).json()["turns"]
    assert [t["turn_id"] for t in around] == ["t3", "t4", "t5", "t6", "t7"]
    assert request("GET", "/v1/transcript/turns/nope/around", headers=auth).status_code == 404
    convs = request("GET", "/v1/transcript/conversations", headers=auth).json()["conversations"]
    assert [(c["conversation_id"], c["messages"]) for c in convs] == [("c2", 1), ("c1", 8)]


def test_clients_cannot_see_or_delete_each_others_transcripts():
    a, b = make_client("a"), make_client("b")
    upload(a, [turn(1)])
    assert request("GET", "/v1/transcript", headers=b).json()["turns"] == []
    assert request("GET", "/v1/transcript/turns/t1/around", headers=b).status_code == 404
    # the same turn id for a different client is a different turn
    assert upload(b, [turn(1)]).json()["accepted"] == 1
    assert request("DELETE", "/v1/transcript/turns/t1", headers=b).json() == {"deleted": 2 - 1}
    assert len(request("GET", "/v1/transcript", headers=a).json()["turns"]) == 1  # a's copy is untouched
    # deleting an id before it ever synced still holds: it is refused when it arrives
    request("DELETE", "/v1/transcript/turns/t9", headers=a)
    assert upload(a, [turn(9)]).json()["rejected"][0]["reason"] == "deleted"


def test_deleted_turns_do_not_come_back_from_a_stale_queue():
    auth = make_client("a")
    upload(auth, [turn(1), turn(1, "assistant"), turn(2, conv="c2"), turn(3, conv="c2")])
    assert request("DELETE", "/v1/transcript/turns/t1", headers=auth).json() == {"deleted": 2}
    assert upload(auth, [turn(1), turn(1, "assistant")]).json()["rejected"][0]["reason"] == "deleted"
    assert request("DELETE", "/v1/transcript/conversations/c2", headers=auth).json() == {"deleted": 2}
    assert upload(auth, [turn(4, conv="c2")]).json()["rejected"][0]["reason"] == "deleted"
    assert request("GET", "/v1/transcript", headers=auth).json()["turns"] == []


def test_delete_all_needs_confirmation_and_allows_new_history_afterwards():
    auth = make_client("a")
    upload(auth, [turn(1), turn(2)])
    assert request("DELETE", "/v1/transcript", headers=auth).status_code == 400
    assert request("DELETE", "/v1/transcript", params={"confirm": "all"}, headers=auth).json() == {"deleted": 2}
    assert upload(auth, [turn(3)]).json()["rejected"][0]["reason"] == "deleted"  # older than the deletion
    fresh = turn(4, conv="new", at=int(time.time() * 1000) + 5000)
    assert upload(auth, [fresh]).json()["accepted"] == 1


def test_chat_with_a_turn_id_is_stored_once_even_if_synced_too():
    auth = make_client("a")

    async def fake_generate_with_meta(message, history=None, request_context=None):
        return {"reply": "hello back", "tool_calls": [], "provider": "fake", "handled_by": "fake"}

    app.state.runtime.ai_service.generate_with_meta = fake_generate_with_meta
    sent = request("POST", "/chat", json={"message": "hi there", "conversation_id": "cc", "turn_id": "tc1", "occurred_at": T0}, headers=auth)
    assert sent.status_code == 200, sent.text
    again = upload(auth, [
        {"turn_id": "tc1", "conversation_id": "cc", "role": "user", "content": "hi there", "occurred_at": T0},
        {"turn_id": "tc1", "conversation_id": "cc", "role": "assistant", "content": "hello back", "occurred_at": T0 + 1},
    ]).json()
    assert again["accepted"] == 0 and again["duplicates"] == 2
    turns = request("GET", "/v1/transcript", params={"conversation_id": "cc"}, headers=auth).json()["turns"]
    assert [(t["role"], t["content"]) for t in turns] == [("assistant", "hello back"), ("user", "hi there")]
    # a deleted turn is not re-created by a later chat request with the same id
    request("DELETE", "/v1/transcript/turns/tc1", headers=auth)
    request("POST", "/chat", json={"message": "hi there", "conversation_id": "cc", "turn_id": "tc1"}, headers=auth)
    assert request("GET", "/v1/transcript", params={"conversation_id": "cc"}, headers=auth).json()["turns"] == []


def test_chat_without_a_turn_id_still_works_and_gets_server_ids():
    auth = make_client("a")

    async def fake(message, history=None, request_context=None):
        return {"reply": "ok", "tool_calls": [], "provider": "fake", "handled_by": "fake"}

    app.state.runtime.ai_service.generate_with_meta = fake
    assert request("POST", "/chat", json={"message": "plain"}, headers=auth).status_code == 200
    turns = request("GET", "/v1/transcript", headers=auth).json()["turns"]
    assert len(turns) == 2 and all(t["turn_id"].startswith("srv-") for t in turns)


def test_history_orders_by_when_it_happened_not_by_when_it_arrived():
    auth = make_client("a")
    upload(auth, [turn(2, conv="h", at=T0 + 2000), turn(1, conv="h", at=T0 + 1000)])  # arrives out of order
    client_id = request("GET", "/v1/transcript", headers=auth).json()["turns"][0]  # noqa: F841
    cid = app.state.runtime.clients_repo.list_clients()[-1]["client_id"]
    history = app.state.runtime.memory_store.get_recent_messages("h", limit=10, client_id=cid)
    assert [m["content"] for m in history] == ["user message 1", "user message 2"]


def test_migration_backfills_old_messages(tmp_path):
    from service.storage.db import SQLiteDB

    path = str(tmp_path / "old.db")
    db = SQLiteDB(path)
    raw = sqlite3.connect(path)
    raw.execute("INSERT INTO messages (client_id, conversation_id, role, content, created_at) VALUES ('c', 'conv', 'user', 'old one', '2024-05-01 10:00:00')")
    raw.execute("UPDATE messages SET turn_id = NULL, occurred_at = NULL")
    raw.commit()
    raw.close()
    SQLiteDB(path)  # starting again migrates
    row = sqlite3.connect(path).execute("SELECT turn_id, occurred_at FROM messages").fetchone()
    assert row[0].startswith("legacy-") and row[1] == 1714557600000


def test_upload_replaces_what_an_escalated_chat_stored_for_the_same_turn():
    auth = make_client("wrap")

    async def fake_generate_with_meta(message, history=None, request_context=None):
        return {"reply": "About six miles.", "tool_calls": [], "provider": "fake", "handled_by": "fake"}

    app.state.runtime.ai_service.generate_with_meta = fake_generate_with_meta
    wrapper = "Use the web findings below to answer.\nQuestion: how far is it to helper?\nWeb findings:\n..."
    sent = request("POST", "/chat", json={
        "message": wrapper, "transcript_message": "how far is it to helper?",
        "conversation_id": "w", "turn_id": "tw1", "occurred_at": T0}, headers=auth)
    assert sent.status_code == 200, sent.text
    turns = request("GET", "/v1/transcript", params={"conversation_id": "w"}, headers=auth).json()["turns"]
    assert sorted((t["role"], t["content"]) for t in turns) == [
        ("assistant", "About six miles."), ("user", "how far is it to helper?")]

    # the device's own record wins, including its conversation id, and nothing is duplicated
    first = upload(auth, [
        {"turn_id": "tw1", "conversation_id": "main", "role": "user", "content": "how far is it to Helper?", "occurred_at": T0 - 5},
        {"turn_id": "tw1", "conversation_id": "main", "role": "assistant", "content": "About six miles.", "occurred_at": T0 + 9},
    ]).json()
    assert first["accepted"] == 0 and first["duplicates"] == 2
    turns = request("GET", "/v1/transcript", params={"conversation_id": "main"}, headers=auth).json()["turns"]
    assert sorted((t["role"], t["content"]) for t in turns) == [
        ("assistant", "About six miles."), ("user", "how far is it to Helper?")]
    assert request("GET", "/v1/transcript", params={"conversation_id": "w"}, headers=auth).json()["turns"] == []


def test_only_a_search_orty_ran_himself_is_recorded():
    auth = make_client("search")

    async def tool_generate(message, history=None, request_context=None):
        return {"reply": "I found this on the web: Helper.", "tool_calls": [], "provider": "tool", "handled_by": "tool"}

    async def plain_generate(message, history=None, request_context=None):
        return {"reply": "ok", "tool_calls": [], "provider": "fake", "handled_by": "fake"}

    app.state.runtime.ai_service.generate_with_meta = tool_generate
    request("POST", "/chat", json={"message": "/tool web_search distance to helper utah", "conversation_id": "s1",
                                    "turn_id": "ts1", "occurred_at": T0}, headers=auth)
    # a prompt the phone built from its own search is not a tool call by Orty
    app.state.runtime.ai_service.generate_with_meta = plain_generate
    request("POST", "/chat", json={"message": "Use the web findings below...\nWeb findings: x", "conversation_id": "s2",
                                    "transcript_message": "how far?", "turn_id": "ts2", "occurred_at": T0 + 5}, headers=auth)
    first = request("GET", "/v1/transcript", params={"conversation_id": "s1"}, headers=auth).json()["turns"]
    second = request("GET", "/v1/transcript", params={"conversation_id": "s2"}, headers=auth).json()["turns"]
    assert [t["role"] for t in first].count("tool") == 1
    assert next(t for t in first if t["role"] == "tool")["content"] == "web_search: distance to helper utah"
    assert "tool" not in [t["role"] for t in second]
    # tool rows are not fed back to the model as history
    history = app.state.runtime.memory_store.get_recent_messages("s1", limit=10)
    assert all(m["role"] in ("user", "assistant") for m in history)


def test_admin_chat_sees_client_activity_counts_but_never_content():
    from service.ai import ChatRequestContext

    auth = make_client("watched-phone")
    secret = "my private sentence about the dentist"
    now = int(time.time() * 1000)
    assert upload(auth, [
        {"turn_id": "act1", "conversation_id": "main", "role": "user", "content": secret, "occurred_at": now - 5000},
        {"turn_id": "act1", "conversation_id": "main", "role": "assistant", "content": "noted", "occurred_at": now - 4000},
        {"turn_id": "act2", "conversation_id": "main", "role": "user", "content": "second", "occurred_at": now - 3000},
    ]).json()["accepted"] == 3

    ai = app.state.runtime.ai_service
    admin_prompt = ai._build_system_prompt(ChatRequestContext(
        channel="orty_web_ui", current_client={"client_id": "admin", "name": "root", "is_admin": True}))
    assert "Client activity (counts only" in admin_prompt
    line = next(l for l in admin_prompt.splitlines() if l.strip().startswith("- watched-phone:"))
    assert "2 turns in 1 conversation(s)" in line and "2 in the last 24h" in line
    assert secret not in admin_prompt and "second" not in admin_prompt

    # a client's own chat does not get the other clients' activity
    client_prompt = ai._build_system_prompt(ChatRequestContext(
        channel="api", client_system_prompt="You are Jane.", assistant_name="Jane"))
    assert "Client activity" not in client_prompt and "watched-phone" not in client_prompt.split("Live server awareness")[0]

    # the explicit tool shows counts too
    overview = asyncio.run(ai._tool_clients_overview(""))  # the tool body; access is checked before it runs
    assert "watched-phone" in overview and "2 turns" in overview and secret not in overview


def test_overview_tools_are_open_to_every_client_but_scoped_to_the_caller_and_the_admin_chat_is_an_admin_client(monkeypatch):
    runtime = app.state.runtime
    other = make_client("ordinary-phone")
    asked = lambda auth, text: request("POST", "/chat", json={"message": text, "persist": False}, headers=auth).json()["reply"]

    # an ordinary client may use it, but sees only itself
    mine = asked(other, "/tool clients_overview")
    assert "ordinary-phone" in mine and "Your client:" in mine and "Managed clients:" not in mine
    assert "watched-phone" not in mine

    # the other overview tools are scoped the same way: naming another client's id does not widen them
    asked({"x-orty-secret": settings.ORTY_SHARED_SECRET}, "/tool echo hi")  # makes sure the primary client exists
    primary_id = runtime.clients_repo.get_primary_client()["client_id"]
    other_id = next(c["client_id"] for c in runtime.clients_repo.list_clients() if c["name"] == "ordinary-phone")
    runtime.memory_records_repo.create_record(client_id=primary_id, memory_type="fact", content="primary secret fact", summary="primary secret fact", tags=[], importance=0.5, source="test")
    memory_reply = asked(other, f"/tool memory_overview {primary_id}")
    assert "primary secret fact" not in memory_reply and primary_id[:8] not in memory_reply
    assert other_id[:8] in memory_reply

    # the shared secret authenticates as the primary client, which is an admin
    admin_secret = {"x-orty-secret": settings.ORTY_SHARED_SECRET}
    reply = asked(admin_secret, "/tool clients_overview")
    assert "Managed clients:" in reply and "ordinary-phone" in reply

    # the web UI admin chat runs as the primary client, and the server records that client as an admin
    captured = {}

    async def fake_generate(message, history=None, request_context=None):
        captured["ctx"] = request_context
        return "ok"

    monkeypatch.setattr(runtime.ai_service, "generate", fake_generate)
    monkeypatch.setattr(settings, "ORTY_UI_ADMIN_SECRET", "ui-admin-secret")
    from tests.test_api import _ui_admin_headers
    assert request("POST", "/ui/chat", json={"message": "hi"}, headers=_ui_admin_headers(monkeypatch)).status_code == 200
    ui_client = captured["ctx"].current_client
    assert ui_client["is_primary"] and runtime.clients_repo.is_admin(ui_client["client_id"])
    assert request("POST", "/ui/chat", json={"message": "hi"}).status_code == 401
    # a client cannot make itself the admin chat by naming the channel: /chat is always the api channel
    from service.ai import ChatRequestContext
    forged = ChatRequestContext(channel="orty_web_ui", current_client={"client_id": "x", "name": "x", "is_admin": False})
    assert "Client activity" not in runtime.ai_service._build_system_prompt(forged)
