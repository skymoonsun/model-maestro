"""Calls the gateway makes to a model on its own behalf.

Routing sometimes needs a model's help before it can route — a classifier to
name a request's category, an embedding to compare it with. Such a call goes
through the gateway's own proxy IN PROCESS: no HTTP request to itself, and no
credential that would have to be accepted on the model endpoints.

The proxy tells such a call from a client's by ``inside_internal_call()`` —
state of the running task, not a mark on the request body, which a client
could put there too. Two things keep the call from disturbing the request it
is made for:

- It runs in its own task, so the per-request state it sets up (attempt
  trail, routing trace, fallback gate) is a copy and the caller's is untouched.
- A call made from inside such a call is refused. A classifier model that is
  itself a group routed by a classifier would otherwise recurse without end.

Nothing here raises: a failed, slow or refused call returns None and the
caller routes without the answer.
"""

import asyncio
import logging
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# A classifier may think before it answers; leave it room to do both.
_MAX_ANSWER_TOKENS = 1024

_inside: ContextVar[bool] = ContextVar("maestro_internal_call", default=False)


def inside_internal_call() -> bool:
    """Is the current code running as part of a call the gateway made on its own behalf?"""
    return _inside.get()


async def _run(endpoint: str, body: Dict[str, Any], timeout: float) -> Optional[Any]:
    if _inside.get():
        logger.warning(f"[Internal] nested internal call to {endpoint} refused")
        return None

    async def call() -> Any:
        _inside.set(True)
        from app import proxy as proxy_module

        return await proxy_module.ollama_proxy.proxy_request(
            method="POST", endpoint=endpoint, data=dict(body),
            stream=False, username=None, source="Internal", url_path=endpoint,
        )

    try:
        # create_task gives the call a COPY of this context to work in.
        return await asyncio.wait_for(asyncio.create_task(call()), timeout)
    except asyncio.TimeoutError:
        logger.warning(f"[Internal] call to {endpoint} ({body.get('model')}) timed out after {timeout}s")
    except Exception as exc:  # noqa: BLE001 — HTTPException included
        logger.warning(f"[Internal] call to {endpoint} ({body.get('model')}) failed: {exc}")
    return None


async def chat_text(model: str, messages: List[Dict[str, Any]], timeout: float) -> Optional[str]:
    """Ask a chat model and return the text of its answer, or None."""
    result = await _run("/v1/chat/completions", {
        "model": model, "messages": messages, "stream": False,
        "temperature": 0, "max_tokens": _MAX_ANSWER_TOKENS,
    }, timeout)
    if not isinstance(result, dict):
        return None
    choices = result.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    return None


async def embed(model: str, text: str, timeout: float) -> Optional[List[float]]:
    """The embedding vector of a text, or None."""
    result = await _run("/api/embed", {"model": model, "input": text}, timeout)
    if not isinstance(result, dict):
        return None
    vectors = result.get("embeddings")
    if isinstance(vectors, list) and vectors and isinstance(vectors[0], list) and vectors[0]:
        return vectors[0]
    return None
