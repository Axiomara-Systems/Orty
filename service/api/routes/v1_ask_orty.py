"""ask_orty: a client's explicit message to the Orty identity (the background loop), answered as Orty.

Different from `escalation_context` on /chat, where Orty answers as the client's own assistant inside the
client's request. Here the client talks to Orty himself, the work is queued, and the answer is fetched later.
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from service.api.deps import get_request_auth, get_runtime

router = APIRouter(prefix="/v1/ask-orty", tags=["v1-ask-orty"])

MAX_OPEN_PER_CLIENT = 5


class AskOrtyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


@router.post("", status_code=202)
async def ask_orty(payload: AskOrtyRequest, request: Request, auth: dict = Depends(get_request_auth)):
    runtime = get_runtime(request)
    source = f"client:{auth['client_id']}"
    if runtime.loop_queue.count_open_for_source(source) >= MAX_OPEN_PER_CLIENT:
        raise HTTPException(status_code=429, detail="Too many open questions for Orty; wait for an answer first")
    item = runtime.loop_queue.enqueue(source=source, kind="ask_orty", payload={"message": payload.message})
    return {"item_id": item["item_id"], "status": item["status"]}


@router.get("/{item_id}")
async def get_answer(item_id: str, request: Request, auth: dict = Depends(get_request_auth)):
    runtime = get_runtime(request)
    item = runtime.loop_queue.get(item_id)
    # A client sees only its own items; anything else looks like it does not exist.
    if not item or item["kind"] != "ask_orty" or item["source"] != f"client:{auth['client_id']}":
        raise HTTPException(status_code=404, detail="Not found")
    body = {"item_id": item["item_id"], "status": item["status"]}
    if item["status"] == "done":
        body["answer"] = item["result"]["answer"]  # the answer only; the decision record stays with Orty
    elif item["status"] == "failed":
        body["error"] = "Orty could not answer this"
    return body
