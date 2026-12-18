"""Transcript: the client's whole conversation history, uploaded by the device and recalled on demand.

Everything is scoped to the calling client. Nobody, admins included, reads another client's transcript here.
"""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from service.api.deps import get_request_auth, get_runtime
from service.storage.transcript_repo import MAX_BATCH, MAX_CONTENT_CHARS

router = APIRouter(prefix="/v1/transcript", tags=["v1-transcript"])


class TurnIn(BaseModel):
    turn_id: str = Field(min_length=1, max_length=100)
    conversation_id: str = Field(min_length=1, max_length=100)
    role: str
    content: str = Field(max_length=MAX_CONTENT_CHARS * 2)  # oversize is reported per turn, not as a failed batch
    occurred_at: int


class TurnsUpload(BaseModel):
    turns: list[TurnIn] = Field(min_length=1, max_length=MAX_BATCH)


@router.post("/turns")
async def upload_turns(payload: TurnsUpload, request: Request, auth: dict = Depends(get_request_auth)):
    repo = get_runtime(request).transcript_repo
    return repo.add_turns(auth["client_id"], [t.model_dump() for t in payload.turns])


@router.get("")
async def search_transcript(
    request: Request,
    auth: dict = Depends(get_request_auth),
    conversation_id: str | None = None,
    q: str | None = Query(default=None, max_length=200),
    since: int | None = Query(default=None, ge=0),
    until: int | None = Query(default=None, ge=0),
    before: int | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
):
    repo = get_runtime(request).transcript_repo
    return repo.search(
        auth["client_id"], conversation_id=conversation_id, text=q, since=since, until=until, before=before, limit=limit
    )


@router.get("/conversations")
async def list_conversations(request: Request, auth: dict = Depends(get_request_auth), limit: int = Query(default=100, ge=1, le=500)):
    return {"conversations": get_runtime(request).transcript_repo.conversations(auth["client_id"], limit)}


@router.get("/turns/{turn_id}/around")
async def turns_around(
    turn_id: str,
    request: Request,
    auth: dict = Depends(get_request_auth),
    before: int = Query(default=5, ge=0, le=50),
    after: int = Query(default=5, ge=0, le=50),
):
    turns = get_runtime(request).transcript_repo.around(auth["client_id"], turn_id, before, after)
    if turns is None:
        raise HTTPException(status_code=404, detail="Not found")
    return {"turns": turns}


@router.delete("/turns/{turn_id}")
async def delete_turn(turn_id: str, request: Request, auth: dict = Depends(get_request_auth)):
    return {"deleted": get_runtime(request).transcript_repo.delete_turn(auth["client_id"], turn_id)}


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request, auth: dict = Depends(get_request_auth)):
    return {"deleted": get_runtime(request).transcript_repo.delete_conversation(auth["client_id"], conversation_id)}


@router.delete("")
async def delete_everything(request: Request, auth: dict = Depends(get_request_auth), confirm: str = ""):
    if confirm != "all":
        raise HTTPException(status_code=400, detail="Pass confirm=all to delete the whole transcript")
    return {"deleted": get_runtime(request).transcript_repo.delete_all(auth["client_id"])}
