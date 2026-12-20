import asyncio

import httpx

from service.api import app
from service.api.deps import ensure_primary_client
from service.config import settings


async def _request(method: str, path: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, **kwargs)


def request(method: str, path: str, **kwargs) -> httpx.Response:
    return asyncio.run(_request(method, path, **kwargs))


def make_client(name: str) -> tuple[dict, dict]:
    created = request("POST", "/v1/clients", json={"name": name}, headers={"x-orty-secret": settings.ORTY_SHARED_SECRET}).json()
    token = request("POST", "/v1/auth/token", json={"client_id": created["client_id"], "client_token": created["client_token"]}).json()["access_token"]
    return created, {"Authorization": f"Bearer {token}"}


class FakeAI:
    def __init__(self, reply="Here is what I can say."):
        self.reply = reply
        self.calls = []

    async def generate(self, message, history=None, request_context=None):
        self.calls.append({"message": message, "history": history, "context": request_context})
        return self.reply


def runtime():
    return app.state.runtime


def add_user_record(client_id: str, text: str):
    return runtime().memory_records_repo.create_record(
        client_id=client_id, memory_type="note", content=text, summary=text, tags=[], importance=0.5, source="alfred"
    )


def test_scope_defaults_to_user_and_other_scopes_are_invisible_unless_asked():
    primary = ensure_primary_client(None)
    repo = runtime().memory_records_repo
    add_user_record(primary["client_id"], "a user fact")
    repo.create_record(client_id=primary["client_id"], memory_type="n", content="op note", summary=None, tags=[],
                       importance=0.5, source="loop", scope="operational", owner="task:1")
    assert [r["content"] for r in repo.list_records(client_id=primary["client_id"])] == ["a user fact"]
    assert [r["content"] for r in repo.list_records(client_id=primary["client_id"], scope="operational")] == ["op note"]
    assert repo.list_records(client_id=primary["client_id"], scope="operational", owner="task:2") == []
    # the Android sync paths never see or delete operational records
    assert repo.list_active_sync_records(client_id=primary["client_id"], source="loop") == []
    assert repo.soft_delete_sync_records_missing_keys(client_id=primary["client_id"], source="loop", keep_external_keys=[]) == 0
    assert len(repo.list_records(client_id=primary["client_id"], scope="operational")) == 1


def test_unknown_scope_is_refused():
    primary = ensure_primary_client(None)
    try:
        runtime().memory_records_repo.create_record(client_id=primary["client_id"], memory_type="n", content="x", summary=None,
                                                    tags=[], importance=0.5, source="s", scope="secret")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_queue_claims_each_item_once_and_requeues_stale_claims():
    q = runtime().loop_queue
    item = q.enqueue(source="client:x", kind="ask_orty", payload={"message": "hi"})
    first = q.claim_next()
    assert first["item_id"] == item["item_id"] and first["status"] == "claimed"
    assert q.claim_next() is None
    assert q.requeue_stale_claims("9999-01-01T00:00:00+00:00") == 1
    assert q.claim_next()["item_id"] == item["item_id"]


def test_ask_orty_round_trip_tags_the_client_and_both_sides_remember():
    ensure_primary_client(None)
    alfred, alfred_auth = make_client("alfred")
    other, other_auth = make_client("someone-else")
    add_user_record(alfred["client_id"], "Alfred user prefers short answers")
    add_user_record(other["client_id"], "SECRET of the other client")
    ai = FakeAI("I can help with that.")
    runtime().orty_loop.ai_service = ai

    posted = request("POST", "/v1/ask-orty", json={"message": "What do you know about me?"}, headers=alfred_auth)
    assert posted.status_code == 202
    item_id = posted.json()["item_id"]
    assert request("GET", f"/v1/ask-orty/{item_id}", headers=alfred_auth).json()["status"] == "queued"

    assert asyncio.run(runtime().orty_loop.run_once()) is True
    done = request("GET", f"/v1/ask-orty/{item_id}", headers=alfred_auth).json()
    assert done == {"item_id": item_id, "status": "done", "answer": "I can help with that."}

    # Orty drew only on the asking client's own records, and was not given the admin context
    call = ai.calls[0]
    assert "Alfred user prefers short answers" in call["message"] and "SECRET" not in call["message"]
    assert call["context"].current_client["is_admin"] is False and call["context"].channel == "orty_loop"

    # another client cannot see the item
    assert request("GET", f"/v1/ask-orty/{item_id}", headers=other_auth).status_code == 404

    # both sides remember, each from its own point of view
    orty = ensure_primary_client(None)
    repo = runtime().memory_records_repo
    ours = repo.list_records(client_id=orty["client_id"], scope="operational", owner=f"client:{alfred['client_id']}")
    assert len(ours) == 1 and "I answered: I can help with that." in ours[0]["content"]
    theirs = repo.list_records(client_id=alfred["client_id"], source="ask_orty")
    assert len(theirs) == 1 and theirs[0]["content"].startswith("I asked Orty:") and theirs[0]["scope"] == "user"
    # the exchange is in Orty's loop session, tagged with the client it came from
    events = runtime().loop_sessions.load(orty["client_id"])["events"]
    assert events[0]["origin"] == f"client:{alfred['client_id']}" and events[1]["origin"] == "loop"


def test_failed_item_reports_a_plain_error_and_the_loop_survives():
    ensure_primary_client(None)
    _, auth = make_client("c")

    class Broken:
        async def generate(self, *a, **k):
            raise RuntimeError("model down")

    runtime().orty_loop.ai_service = Broken()
    item_id = request("POST", "/v1/ask-orty", json={"message": "hello"}, headers=auth).json()["item_id"]
    assert asyncio.run(runtime().orty_loop.run_once()) is True
    body = request("GET", f"/v1/ask-orty/{item_id}", headers=auth).json()
    assert body == {"item_id": item_id, "status": "failed", "error": "Orty could not answer this"}
    assert asyncio.run(runtime().orty_loop.run_once()) is False


def test_open_questions_are_rate_limited_per_client():
    ensure_primary_client(None)
    _, auth = make_client("chatty")
    codes = [request("POST", "/v1/ask-orty", json={"message": f"q{i}"}, headers=auth).status_code for i in range(7)]
    assert codes == [202] * 5 + [429] * 2


def test_admin_chat_exchange_attaches_to_the_loop_session():
    orty = ensure_primary_client(None)
    runtime().orty_loop.note_operator_exchange("status?", "all quiet")
    events = runtime().loop_sessions.load(orty["client_id"])["events"]
    assert [(e["origin"], e["text"]) for e in events] == [("operator", "status?"), ("loop", "all quiet")]
    status = runtime().orty_loop.status()
    assert status["running"] is False and status["queue"]["queued"] == 0


def test_loop_is_off_by_default():
    assert settings.ORTY_LOOP_ENABLED is False


def test_loop_starts_and_stops_cleanly_and_answers_queued_items():
    ensure_primary_client(None)
    created, _ = make_client("c2")
    auth_client_id = created["client_id"]
    ai = FakeAI("done")

    async def scenario():
        loop = runtime().orty_loop
        loop.ai_service = ai
        loop.poll_seconds = 0.05
        asked = runtime().loop_queue.enqueue(source=f"client:{auth_client_id}", kind="ask_orty", payload={"message": "go"})
        loop.start()
        for _ in range(100):
            if runtime().loop_queue.get(asked["item_id"])["status"] == "done":
                break
            await asyncio.sleep(0.05)
        running = loop.status()["running"]
        await loop.stop()
        return running, loop.status()["running"], runtime().loop_queue.get(asked["item_id"])["status"]

    running_during, running_after, asked_status = asyncio.run(scenario())
    assert running_during is True and running_after is False
    assert asked_status == "done"
