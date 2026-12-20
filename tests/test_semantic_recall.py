import asyncio
import time

import httpx

from service.api import app
from service.config import settings
from service.embeddings.embedder import FakeEmbedder
from service.embeddings.indexer import EmbeddingIndexer
from service.embeddings.retriever import HybridRetriever, RecallWeights, format_recall
from service.embeddings.store import EmbeddingStore, cosine_scores, pack, unpack


async def _request(method, path, **kw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        return await c.request(method, path, **kw)


def request(method, path, **kw):
    return asyncio.run(_request(method, path, **kw))


def make_client(name):
    created = request("POST", "/v1/clients", json={"name": name}, headers={"x-orty-secret": settings.ORTY_SHARED_SECRET}).json()
    token = request("POST", "/v1/auth/token", json={"client_id": created["client_id"], "client_token": created["client_token"]}).json()["access_token"]
    return created["client_id"], {"Authorization": f"Bearer {token}"}


NOW = int(time.time() * 1000)
DAY = 24 * 3600 * 1000


def stack(fake=None):
    runtime = app.state.runtime
    embedder = fake or FakeEmbedder()
    store = EmbeddingStore(runtime.db, embedder.model)
    indexer = EmbeddingIndexer(db=runtime.db, store=store, embedder=embedder)
    return runtime, embedder, store, indexer, HybridRetriever(db=runtime.db, store=store, embedder=embedder)


def upload(auth, turns):
    return request("POST", "/v1/transcript/turns", json={"turns": turns}, headers=auth)


def tt(n, text, role="user", conv="c1", days_ago=1):
    return {"turn_id": f"{conv}-{n}", "conversation_id": conv, "role": role, "content": text, "occurred_at": NOW - days_ago * DAY}


def test_pack_roundtrip_and_cosine():
    vec = [0.5, -1.25, 3.0]
    assert unpack(pack(vec)) == vec
    scores = cosine_scores([1.0, 0.0], [[1.0, 0.0], [0.0, 1.0], [-1.0, 0.0]])
    assert [round(s, 3) for s in scores] == [1.0, 0.0, -1.0]
    assert cosine_scores([1.0], []) == []


def test_indexer_backfills_old_turns_and_is_idempotent():
    cid, auth = make_client("a")
    upload(auth, [tt(i, f"talked about topic number {i}") for i in range(5)])
    runtime, _, store, indexer, _ = stack()
    assert indexer.pending_count() >= 5
    while indexer.index_batch(limit=2):
        pass
    assert indexer.pending_count() == 0
    assert store.counts()["message"] >= 5
    assert indexer.index_batch() == 0  # nothing is embedded twice


def test_semantic_search_finds_the_right_old_turn_and_dates_it():
    cid, auth = make_client("a")
    upload(auth, [
        tt(1, "my sister Maria lives in Lisbon and we plan a trip in spring", days_ago=40),
        tt(2, "remind me to buy oat milk and coffee filters", days_ago=2),
        tt(3, "the garage door code changed last week", days_ago=3),
        tt(4, "what is the weather like", days_ago=1),
    ])
    _, _, _, indexer, retriever = stack()
    while indexer.index_batch():
        pass
    result = retriever.retrieve(cid, "when are we visiting Maria in Lisbon", now_ms=NOW)
    assert result.mode == "semantic"
    assert "Maria" in result.items[0].text
    block = format_recall(result, now_ms=NOW)
    assert "40 days ago" in block and "Maria" in block


def test_recall_never_crosses_clients_or_scopes():
    a, auth_a = make_client("a")
    b, auth_b = make_client("b")
    upload(auth_a, [tt(1, "the secret launch code is tangerine")])
    upload(auth_b, [tt(1, "my favourite colour is green")])
    _, _, _, indexer, retriever = stack()
    while indexer.index_batch():
        pass
    result = retriever.retrieve(b, "what is the launch code tangerine")
    assert all("tangerine" not in i.text for i in result.items)


def test_escalated_turns_skip_what_is_already_in_the_prompt():
    cid, auth = make_client("a")
    upload(auth, [tt(i, f"apples are great number {i}", conv="live", days_ago=0) for i in range(3)]
           + [tt(9, "apples were on sale in march", conv="old", days_ago=60)])
    _, _, _, indexer, retriever = stack()
    while indexer.index_batch():
        pass
    result = retriever.retrieve(cid, "apples", conversation_id="live", exclude_recent_in_conversation=20)
    assert [i.text for i in result.items] == ["apples were on sale in march"]


def test_near_duplicates_do_not_fill_the_budget():
    cid, auth = make_client("a")
    upload(auth, [tt(i, "remember to call the dentist about the appointment", conv=f"d{i}", days_ago=i + 1) for i in range(5)]
           + [tt(20, "the dentist appointment moved to tuesday", conv="e", days_ago=1)])
    _, _, _, indexer, retriever = stack()
    while indexer.index_batch():
        pass
    result = retriever.retrieve(cid, "dentist appointment")
    texts = [i.text for i in result.items]
    assert texts.count("remember to call the dentist about the appointment") == 1
    assert "the dentist appointment moved to tuesday" in texts


def test_falls_back_to_keywords_when_the_embedder_is_down():
    cid, auth = make_client("a")
    upload(auth, [tt(1, "we booked the cabin for july", days_ago=10), tt(2, "unrelated chatter", days_ago=1)])

    class Broken(FakeEmbedder):
        def embed_query(self, text):
            raise ConnectionError("ollama is down")

    _, _, _, _, retriever = stack(Broken())
    result = retriever.retrieve(cid, "when is the cabin booked")
    assert result.mode == "keyword_fallback"
    assert [i.text for i in result.items] == ["we booked the cabin for july"]


def test_indexer_survives_a_failing_embedder():
    class Broken(FakeEmbedder):
        def embed_documents(self, texts):
            raise ConnectionError("down")

    cid, auth = make_client("a")
    upload(auth, [tt(1, "hello there")])
    _, _, _, indexer, _ = stack(Broken())

    async def run():
        indexer.backoff_seconds = 0.05
        indexer.start()
        await asyncio.sleep(0.3)
        status = indexer.status()
        await indexer.stop()
        return status

    status = asyncio.run(run())
    assert "ConnectionError" in (status["last_error"] or "")


def test_deleting_text_deletes_its_vectors():
    cid, auth = make_client("a")
    upload(auth, [tt(1, "private thing one", conv="x"), tt(2, "private thing two", conv="y"), tt(3, "private thing three", conv="z")])
    _, _, store, indexer, _ = stack()
    while indexer.index_batch():
        pass
    mine = lambda: [e for e in store.for_client(cid)]  # noqa: E731
    assert len(mine()) == 3
    request("DELETE", "/v1/transcript/turns/x-1", headers=auth)
    assert len(mine()) == 2
    request("DELETE", "/v1/transcript/conversations/y", headers=auth)
    assert len(mine()) == 1
    request("DELETE", "/v1/transcript", params={"confirm": "all"}, headers=auth)
    assert mine() == []


def test_escalated_chat_gets_recall_and_plain_chat_does_not(monkeypatch):
    cid, auth = make_client("a")
    upload(auth, [tt(1, "Maria lives in Lisbon", conv="old", days_ago=30)])
    _, _, _, indexer, retriever = stack()
    while indexer.index_batch():
        pass
    seen = []

    async def fake_generate(message, history=None, request_context=None):
        seen.append(history or [])
        return {"reply": "ok", "tool_calls": [], "provider": "fake", "handled_by": "fake"}

    runtime = app.state.runtime
    monkeypatch.setattr(runtime, "retriever", retriever)
    monkeypatch.setattr(runtime.ai_service, "generate_with_meta", fake_generate)
    monkeypatch.setattr(settings, "ORTY_SEMANTIC_RECALL_ENABLED", True)

    body = {"message": "where does Maria live", "conversation_id": "fresh"}
    request("POST", "/chat", json=body, headers=auth)
    assert not any("Lisbon" in m["content"] for m in seen[-1])  # not escalated: no recall
    request("POST", "/chat", json={**body, "escalation_context": {"local_summary": "short", "recent_messages": []}}, headers=auth)
    assert any("Lisbon" in m["content"] for m in seen[-1])
    monkeypatch.setattr(settings, "ORTY_SEMANTIC_RECALL_ENABLED", False)
    request("POST", "/chat", json={**body, "escalation_context": {"local_summary": "short", "recent_messages": []}}, headers=auth)
    assert not any("Lisbon" in m["content"] for m in seen[-1])  # feature off
