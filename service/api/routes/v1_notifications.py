"""Notifications Orty's loop has left for the calling client. Each client sees only its own."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from service.api.deps import get_request_auth, get_runtime

router = APIRouter(prefix="/v1/notifications", tags=["v1-notifications"])


@router.get("")
async def list_notifications(
    request: Request,
    auth: dict = Depends(get_request_auth),
    unread_only: bool = Query(default=True),
    limit: int = Query(default=50, ge=1, le=200),
):
    repo = get_runtime(request).notifications
    return {"notifications": repo.list_for_client(auth["client_id"], unread_only=unread_only, limit=limit)}


@router.post("/{notification_id}/read")
async def mark_read(notification_id: str, request: Request, auth: dict = Depends(get_request_auth)):
    if not get_runtime(request).notifications.mark_read(auth["client_id"], notification_id):
        raise HTTPException(status_code=404, detail="Not found")  # someone else's looks the same as none
    return {"status": "ok"}
