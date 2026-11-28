"""What the gateway is doing right now: requests in flight, as a feed.

Every model request announces itself when it starts, when the model serving
it changes (a group was resolved, a failover moved it) and when it ends.
Admins read this two ways: the set of requests in flight, and a feed of the
events. Events carry who, which model and how it ended — never the content
of a request.

Kept in Redis so that every gateway process sees the same picture: a hash of
the requests in flight and a pub/sub channel for the feed. Without Redis
there is no live view; requests are served the same.

"Ended" is published exactly once per request. The request's own facts
(``app.request_facts``) remember that it was, so the detailed end from the
request logger and the fallback from the proxy wrapper cannot both go out.
Nothing here raises into a request.
"""

import asyncio
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from app import request_facts

logger = logging.getLogger(__name__)

CHANNEL = "maestro:live:events"
INFLIGHT_KEY = "maestro:live:inflight"
# An entry this old is a request whose process died before it could say it
# ended. No real request runs this long; a long stream must not be dropped.
STALE_AFTER_SEC = 3600
KEEPALIVE_SEC = 15.0

_FACT = "live"  # the in-flight entry of the current request, in its facts
_ENDED = "live_ended"


def _client() -> Optional[Any]:
    from app import redis as redis_module

    manager = getattr(redis_module, "redis_manager", None)
    if manager is None or not getattr(manager, "_connected", False):
        return None
    return getattr(manager, "redis_client", None)


async def _send(event: Dict[str, Any], *, keep: bool) -> None:
    """Publish an event and keep (or drop) the request's in-flight entry."""
    client = _client()
    if client is None:
        return
    try:
        if keep:
            entry = {key: value for key, value in event.items() if key != "type"}
            await client.hset(INFLIGHT_KEY, event["rid"], json.dumps(entry))
        else:
            await client.hdel(INFLIGHT_KEY, event["rid"])
        await client.publish(CHANNEL, json.dumps(event))
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Live] event not published: {exc}")


async def start_current(
    username: Optional[str], model: Optional[str], source: Optional[str], url_path: Optional[str]
) -> None:
    """Announce the request being served. Call once, right after ``request_facts.start()``."""
    entry = {
        "rid": uuid.uuid4().hex, "username": username, "model": model, "group": None,
        "source": source, "url_path": url_path, "ts": time.time(),
    }
    request_facts.note(**{_FACT: entry})
    await _send({"type": "start", **entry}, keep=True)


async def update_current(model: Optional[str] = None, group: Optional[str] = None) -> None:
    """Say that the request is now served by another model, or that it belongs to a group."""
    entry = request_facts.get(_FACT)
    if not entry or request_facts.get(_ENDED):
        return
    changed = False
    if model and model != entry.get("model"):
        entry["model"] = model
        changed = True
    if group and group != entry.get("group"):
        entry["group"] = group
        changed = True
    if changed:
        await _send({"type": "update", **entry}, keep=True)


async def end_current(
    status_code: Optional[int],
    duration_ms: Optional[int] = None,
    total_tokens: Optional[int] = None,
    model: Optional[str] = None,
) -> None:
    """Announce that the request ended. Only the first call for a request does anything."""
    entry = request_facts.get(_FACT)
    if not entry or request_facts.get(_ENDED):
        return
    request_facts.note(**{_ENDED: True})
    if model:
        entry["model"] = model
    if duration_ms is None:
        duration_ms = int((time.time() - float(entry.get("ts") or time.time())) * 1000)
    await _send({
        "type": "end", **entry, "status_code": status_code,
        "duration_ms": duration_ms, "total_tokens": int(total_tokens or 0), "ended_ts": time.time(),
    }, keep=False)


def is_tracked() -> bool:
    """Is the current request one that was announced and has not ended?"""
    return bool(request_facts.get(_FACT)) and not request_facts.get(_ENDED)


async def end_after_body(body: AsyncIterator[Any], on_end: Optional[Any] = None) -> AsyncIterator[Any]:
    """Pass a streamed body through, and make sure the request is announced as ended when it is over.

    The request logger normally ends it with the real outcome. This covers
    the streams it never sees: a client that went away mid-answer (499), or a
    request nobody is logged for. ``on_end(status)`` is called with the same
    status, for whoever else has something to close (the request's trace).
    """
    finished = False
    try:
        async for chunk in body:
            yield chunk
        finished = True
    finally:
        status = 200 if finished else 499
        try:
            await end_current(status)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Live] end after body failed: {exc}")
        if on_end is not None:
            try:
                on_end(status)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[Live] end callback failed: {exc}")


async def get_inflight() -> List[Dict[str, Any]]:
    """The requests in flight, oldest first. Entries of requests that never ended are dropped."""
    client = _client()
    if client is None:
        return []
    try:
        raw = await client.hgetall(INFLIGHT_KEY)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Live] in-flight set unreadable: {exc}")
        return []
    now = time.time()
    entries: List[Dict[str, Any]] = []
    stale: List[str] = []
    for rid, value in (raw or {}).items():
        try:
            entry = json.loads(value)
            if not isinstance(entry, dict) or now - float(entry.get("ts") or 0) > STALE_AFTER_SEC:
                raise ValueError("stale or malformed")
            entries.append(entry)
        except (ValueError, TypeError):
            stale.append(rid)
    if stale:
        try:
            await client.hdel(INFLIGHT_KEY, *stale)
        except Exception:  # noqa: BLE001
            pass
    return sorted(entries, key=lambda entry: entry.get("ts") or 0)


def _frame(event: Optional[str], data: Any) -> str:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data)}\n\n"


async def stream_events(keepalive_sec: float = KEEPALIVE_SEC) -> AsyncIterator[str]:
    """The live feed as server-sent events.

    Starts with a ``snapshot`` event (the requests in flight), then one
    ``data:`` frame per event, and a comment line whenever nothing happened
    for ``keepalive_sec`` so that proxies keep the connection open.
    """
    client = _client()
    pubsub = None
    try:
        if client is not None:
            # Subscribe BEFORE the snapshot: an event in between is then seen
            # twice at worst, never missed.
            pubsub = client.pubsub()
            await pubsub.subscribe(CHANNEL)
        yield _frame("snapshot", {"inflight": await get_inflight()})
        while True:
            message = None
            if pubsub is not None:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=keepalive_sec)
            else:
                await asyncio.sleep(keepalive_sec)
            if message is None:
                yield ": keep-alive\n\n"
                continue
            data = message.get("data")
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            try:
                yield _frame(None, json.loads(data))
            except (ValueError, TypeError):
                continue
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(CHANNEL)
                await pubsub.close()
            except Exception:  # noqa: BLE001
                pass
