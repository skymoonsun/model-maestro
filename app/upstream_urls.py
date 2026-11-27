"""How a request URL is built for a node, and how a node is recognised from one.

Kept free of other app imports so the proxy, the node manager and the admin
API can all share it.

What ``base_url`` means depends on the node type:

- ``openai`` — any OpenAI-compatible provider. ``base_url`` is the provider's
  API ROOT, version segment included when the provider has one:
  ``https://api.openai.com/v1``, ``https://open.bigmodel.cn/api/paas/v4``,
  ``https://api.deepinfra.com/v1/openai``,
  ``https://generativelanguage.googleapis.com/v1beta/openai``, and the bare
  ``https://api.perplexity.ai``. Only the path AFTER the gateway's own ``/v1``
  is appended.
- ``vllm`` — vLLM always serves the OpenAI API under ``/v1``. A base that
  already ends in ``/v1`` (or ``/v4``) gets only the sub-path; any other base
  — a bare ``http://vllm:8000`` or a path-prefix proxy — gets the full
  ``/v1/...`` endpoint.
- every other type: ``base_url`` + endpoint, unchanged.
"""

import re
from typing import Optional

# Node types that speak the OpenAI API.
OPENAI_COMPATIBLE_NODE_TYPES = ("openai", "vllm")

_TRAILING_VERSION_SEGMENT = re.compile(r"/v\d+[a-z]*$")


def is_openai_compatible(node_type: Optional[str]) -> bool:
    """Does this node type speak the OpenAI API (as opposed to Ollama's or a provider-specific one)?"""
    return node_type in OPENAI_COMPATIBLE_NODE_TYPES


def compose_upstream_url(base_url: str, endpoint: str, node_type: str) -> str:
    """The URL a gateway endpoint (``/v1/chat/completions``, ``/api/chat`` ...) maps to on a node."""
    if node_type in OPENAI_COMPATIBLE_NODE_TYPES and endpoint.startswith("/v1/"):
        base = base_url.rstrip("/")
        if node_type == "vllm" and not (base.endswith("/v1") or base.endswith("/v4")):
            return f"{base}{endpoint}"
        return f"{base}{endpoint[3:]}"  # drop the gateway's leading '/v1'
    return f"{base_url}{endpoint}"


def base_url_from_request_url(request_url: str, endpoint: str, fallback: str = "") -> str:
    """Recover a node's base from a URL built by ``compose_upstream_url``.

    The endpoint is not always appended verbatim: a ``/v1/...`` endpoint loses
    its leading ``/v1`` on an API-root base. The result may therefore lack the
    base's trailing version segment (``https://api.openai.com`` for a node
    stored as ``https://api.openai.com/v1``) — compare it with ``same_base``,
    never with ``==``.
    """
    if not endpoint:
        return fallback
    suffixes = [endpoint]
    if endpoint.startswith("/v1/"):
        suffixes.append(endpoint[3:])
    for suffix in suffixes:
        if suffix in request_url:
            return request_url.rsplit(suffix, 1)[0]
    return fallback


def norm_base_for_match(base_url: Optional[str]) -> str:
    """A base URL reduced to what identifies the node: no trailing slash, no trailing version segment."""
    if not base_url:
        return ""
    return _TRAILING_VERSION_SEGMENT.sub("", base_url.rstrip("/"))


def same_base(a: Optional[str], b: Optional[str]) -> bool:
    """Do two base URLs name the same node, allowing for a missing version segment?"""
    if not a or not b:
        return False
    return norm_base_for_match(a) == norm_base_for_match(b)
