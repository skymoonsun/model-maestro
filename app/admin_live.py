"""Admin API for the live view: requests in flight, and a feed of them starting and ending."""

from typing import Any, Dict

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.auth import verify_admin
from app.services import live_events

router = APIRouter(prefix="/admin/live", tags=["Admin - Live"])


@router.get("/inflight")
async def inflight(admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """The requests being served right now, oldest first."""
    return {"inflight": await live_events.get_inflight()}


@router.get("/stream")
async def stream(admin: str = Depends(verify_admin)) -> StreamingResponse:
    """Server-sent events: a ``snapshot`` of the requests in flight, then every start, update and end.

    Each event has ``type``, ``rid``, ``username``, ``model``, ``group``,
    ``source``, ``url_path`` and ``ts``; an ``end`` adds ``status_code``,
    ``duration_ms`` and ``total_tokens``. No request content is ever sent.
    """
    return StreamingResponse(
        live_events.stream_events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
