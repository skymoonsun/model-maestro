"""Exact response cache: the same request gets the same answer without asking a model again.

An answer is stored under a hash of the request as the model would see it —
the final body (admin system prompts included), the name the client asked
for, the shape of the answer (endpoint, streamed or not) and a scope. A later
request with the same hash is answered from Redis, VERBATIM: a plain answer
as the JSON that was returned, a streamed one as the chunks that were sent.
Nothing is re-rendered from one shape into another, so tool calls, reasoning
and finish reasons come back exactly as the model gave them.

Off by default. It takes the master switch (system config ``cache.enabled``)
AND the group's ``cache_enabled`` (or ``cache.ungrouped_enabled`` for a
request that names a model directly). Only deterministic requests are cached
(``temperature`` 0) unless ``cache.allow_nonzero_temperature`` is set.

Scope: an answer is only served back to the user who caused it, unless the
group's ``cache_scope`` is ``global``. A request without a user is not cached.

A client can opt out per request with the ``X-Maestro-Cache`` header:
``no-cache`` skips the lookup (a fresh answer is fetched and stored),
``no-store`` skips the cache altogether.
"""

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Tuple

from app import request_facts

logger = logging.getLogger(__name__)

CACHE_VERSION = "v1"  # bump to abandon every stored answer
KEY_PREFIX = f"maestro:cache:{CACHE_VERSION}:"
CACHEABLE_ENDPOINTS = ("/v1/chat/completions", "/api/chat")
MAX_ENTRY_BYTES = 512 * 1024
DIRECTIVE_HEADER = "x-maestro-cache"
DEFAULT_TTL_SEC = 3600

# Facts noted for the request (app/request_facts.py).
PLAN = "cache_plan"
STATUS = "cache_status"
SAVED = "cache_saved"
AGE = "cache_age"


@dataclass(frozen=True)
class CachePlan:
    """What the cache does for one request."""

    key: str
    ttl: int
    lookup: bool = True
    store: bool = True


def client_directive(headers: Optional[Mapping[str, str]]) -> Optional[str]:
    """``no-cache`` / ``no-store`` when the client asked for it, else None."""
    for name, value in (headers or {}).items():
        if isinstance(name, str) and name.lower() == DIRECTIVE_HEADER:
            value = str(value).strip().lower()
            return value if value in ("no-cache", "no-store") else None
    return None


def _temperature(body: Mapping[str, Any]) -> Any:
    if "temperature" in body:
        return body.get("temperature")
    options = body.get("options")
    return options.get("temperature") if isinstance(options, Mapping) else None


def is_cacheable_request(endpoint: str, body: Any, allow_nonzero_temperature: bool = False) -> Tuple[bool, str]:
    """Can the answer to this request be reused? ``(yes, why not)``."""
    if endpoint not in CACHEABLE_ENDPOINTS:
        return False, "endpoint"
    if not isinstance(body, Mapping) or not isinstance(body.get("messages"), list) or not body["messages"]:
        return False, "no-messages"
    if not allow_nonzero_temperature:
        temperature = _temperature(body)
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)) or temperature != 0:
            return False, "temperature"
    return True, ""


def scope_for(username: Optional[str], group_scope: Optional[str]) -> Optional[str]:
    """Whose answers a request may be served from; None = it takes no part in the cache."""
    if group_scope == "global":
        return "global"
    return f"user:{username}" if username else None


def exact_key(endpoint: str, body: Mapping[str, Any], requested_model: str, stream: bool, scope: str) -> str:
    """The cache key of a request."""
    payload = {
        key: value for key, value in body.items()
        if not (isinstance(key, str) and key.startswith("_")) and key not in ("stream", "stream_options")
    }
    # The member a group resolved to must not split the group's cache.
    payload["model"] = requested_model
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    material = "\n".join([endpoint, "stream" if stream else "plain", scope, canonical])
    return KEY_PREFIX + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _settings() -> Dict[str, Any]:
    from app.services import config_manager

    return {
        "enabled": config_manager.get_bool("cache.enabled", False),
        "ttl": config_manager.get_int("cache.ttl_sec", DEFAULT_TTL_SEC),
        "allow_nonzero_temperature": config_manager.get_bool("cache.allow_nonzero_temperature", False),
        "ungrouped_enabled": config_manager.get_bool("cache.ungrouped_enabled", False),
    }


def plan_for(
    *,
    method: str,
    endpoint: str,
    body: Any,
    requested_model: Optional[str],
    stream: bool,
    username: Optional[str],
    group: Optional[str],
    headers: Optional[Mapping[str, str]] = None,
) -> Optional[CachePlan]:
    """Decide what the cache does for a request; None when it stays out of it.

    ``group`` is the group the request was addressed to (None for a request
    that names a model). ``body`` is the final request body.
    """
    if method.upper() != "POST" or not requested_model:
        return None
    settings = _settings()
    if not settings["enabled"] or settings["ttl"] <= 0:
        return None
    directive = client_directive(headers)
    if directive == "no-store":
        return None
    group_scope: Optional[str] = None
    if group:
        from app.config import model_group_manager

        enabled, group_scope = model_group_manager.get_cache_settings(group)
        if not enabled:
            return None
    elif not settings["ungrouped_enabled"]:
        return None
    if not is_cacheable_request(endpoint, body, settings["allow_nonzero_temperature"])[0]:
        return None
    scope = scope_for(username, group_scope)
    if scope is None:
        return None
    return CachePlan(
        key=exact_key(endpoint, body, requested_model, stream, scope),
        ttl=int(settings["ttl"]), lookup=directive != "no-cache",
    )


def is_cacheable_response(body: Any) -> bool:
    """Is a plain (not streamed) answer one worth keeping: a real completion, not an error."""
    if not isinstance(body, Mapping) or body.get("error"):
        return False
    choices = body.get("choices")
    if isinstance(choices, list) and choices:
        return True
    return isinstance(body.get("message"), Mapping)  # native Ollama shape


def _client() -> Optional[Any]:
    from app import redis as redis_module

    manager = getattr(redis_module, "redis_manager", None)
    if manager is None or not getattr(manager, "_connected", False):
        return None
    return getattr(manager, "redis_client", None)


async def get(key: str) -> Optional[Dict[str, Any]]:
    """A stored answer, or None."""
    client = _client()
    if client is None:
        return None
    try:
        raw = await client.get(key)
        entry = json.loads(raw) if raw else None
        return entry if isinstance(entry, dict) and entry.get("kind") in ("plain", "stream") else None
    except Exception as exc:  # noqa: BLE001 — an unreadable entry is a miss
        logger.debug(f"[Cache] lookup failed: {exc}")
        return None


async def put(plan: CachePlan, kind: str, payload: Any, meta: Optional[Dict[str, Any]] = None,
              media_type: Optional[str] = None) -> bool:
    """Store an answer. False when it was not stored (no Redis, too large)."""
    client = _client()
    if client is None:
        return False
    entry = {"kind": kind, "payload": payload, "media_type": media_type,
             "stored_at": time.time(), "meta": meta or {}}
    try:
        raw = json.dumps(entry, ensure_ascii=False)
        if len(raw.encode("utf-8")) > MAX_ENTRY_BYTES:
            return False
        await client.setex(plan.key, plan.ttl, raw)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Cache] store failed: {exc}")
        return False


async def purge() -> int:
    """Delete every stored answer; returns how many there were."""
    client = _client()
    if client is None:
        return 0
    deleted = 0
    batch: List[str] = []
    async for key in client.scan_iter(match=KEY_PREFIX + "*", count=500):
        batch.append(key)
        if len(batch) >= 500:
            deleted += int(await client.delete(*batch) or 0)
            batch = []
    if batch:
        deleted += int(await client.delete(*batch) or 0)
    return deleted


async def count() -> int:
    """How many answers are stored."""
    client = _client()
    if client is None:
        return 0
    found = 0
    async for _ in client.scan_iter(match=KEY_PREFIX + "*", count=500):
        found += 1
    return found


def _meta_from_facts() -> Dict[str, Any]:
    """What the request cost, as the logger noted it — a later hit saved exactly this."""
    return {
        "model": request_facts.get("final_model"),
        "prompt_tokens": int(request_facts.get("final_prompt_tokens") or 0),
        "completion_tokens": int(request_facts.get("final_completion_tokens") or 0),
        "served_base_url": request_facts.get("served_base_url"),
    }


async def store_plain(plan: CachePlan, body: Any) -> bool:
    """Keep a plain answer, if it is one worth keeping."""
    if not plan.store or not is_cacheable_response(body):
        return False
    return await put(plan, "plain", body, _meta_from_facts())


async def record_stream(plan: CachePlan, body: AsyncIterator[Any], media_type: Optional[str]) -> AsyncIterator[Any]:
    """Pass a streamed answer through and keep it once it ended well.

    Kept only when the stream ran to its end, the request was logged as a
    success (an error inside a stream still arrives with HTTP 200) and the
    whole of it fits the size limit.
    """
    chunks: List[str] = []
    size = 0
    complete = False
    try:
        async for chunk in body:
            if size <= MAX_ENTRY_BYTES:
                text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
                size += len(text)
                chunks.append(text)
            yield chunk
        complete = True
    finally:
        try:
            if complete and plan.store and size <= MAX_ENTRY_BYTES and request_facts.get("final_status") == 200:
                await put(plan, "stream", chunks, _meta_from_facts(), media_type)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Cache] stream not stored: {exc}")


async def replay_stream(chunks: List[str]) -> AsyncIterator[bytes]:
    """A stored streamed answer, chunk for chunk."""
    for chunk in chunks:
        yield chunk.encode("utf-8")


def hit_headers(entry: Mapping[str, Any]) -> Dict[str, str]:
    """Response headers that tell a client its answer came from the cache."""
    age = max(int(time.time() - float(entry.get("stored_at") or time.time())), 0)
    return {"X-Maestro-Cache": "HIT", "X-Maestro-Cache-Age": str(age)}
