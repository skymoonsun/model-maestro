"""Reading a model's context window from what providers report.

Three sources, none of which needs an admin to type anything:

- Ollama's ``/api/show`` answer (``context_length_from_show``),
- an entry of an OpenAI-compatible ``/models`` listing
  (``context_length_from_openai_model``),
- a table of well-known model families (``known_context_length``) for
  providers that publish no context window at all (Bedrock, NVIDIA NIM,
  Cursor and Antigravity list models without one).

Precedence, most specific first — applied in ``ModelMappingManager``:

    mapping (set by an admin) > measured on a node > known family > default

The table only fills gaps: a measured value always overrides it. Its numbers
come from provider documentation and can go stale.
"""

import re
from typing import Any, Dict, List, Optional, Tuple


def _positive_int(raw: Any) -> Optional[int]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def context_length_from_show(show_data: Any) -> Optional[int]:
    """The context length in an Ollama ``/api/show`` answer, or None.

    The key is named after the architecture (``llama.context_length``,
    ``qwen3.context_length`` ...), so the key for ``general.architecture`` is
    tried first and any key ending in ``.context_length`` is accepted after
    that. Zero, negative and non-numeric values count as "not reported":
    storing one would be worse than falling back to the default.
    """
    if not isinstance(show_data, dict):
        return None
    info = show_data.get("model_info")
    if not isinstance(info, dict):
        return None

    architecture = info.get("general.architecture")
    if isinstance(architecture, str) and architecture:
        found = _positive_int(info.get(f"{architecture}.context_length"))
        if found:
            return found
    for key, raw in info.items():
        if isinstance(key, str) and key.endswith(".context_length"):
            found = _positive_int(raw)
            if found:
                return found
    return None


# OpenAI-compatible providers name the context window differently: vLLM says
# max_model_len, OpenRouter context_length, Anthropic max_input_tokens.
_OPENAI_CONTEXT_FIELDS = ("max_model_len", "context_length", "max_input_tokens", "context_window")


def context_length_from_openai_model(model: Any) -> Optional[int]:
    """The context length in one entry of an OpenAI-compatible ``/models`` listing, or None."""
    if not isinstance(model, dict):
        return None
    for field in _OPENAI_CONTEXT_FIELDS:
        found = _positive_int(model.get(field))
        if found:
            return found
    return None


# (pattern, tokens). Matched against the name with "." and "_" turned into
# "-", case-insensitively, anywhere in the name: providers wrap the same model
# in different prefixes and suffixes ("us.anthropic.claude-3-5-sonnet-...-v1:0",
# "anthropic/claude-3.5-sonnet"). ORDER MATTERS — the first match wins, so a
# specific pattern must come before the general one it would also match.
_KNOWN_CONTEXT_PATTERNS: List[Tuple[str, int]] = [
    # Anthropic (same windows through Bedrock)
    (r"claude-(?:[a-z]+-)?[45]", 200_000),
    (r"claude-3", 200_000),
    (r"claude-v?2", 100_000),
    (r"claude-instant", 100_000),

    # Amazon Nova / Titan
    (r"nova-(?:pro|lite)", 300_000),
    (r"nova-premier", 1_000_000),
    (r"nova-micro", 128_000),
    (r"titan-text-express", 8_192),
    (r"titan-text-lite", 4_096),
    (r"titan-embed", 8_192),

    # Meta Llama
    (r"llama-?4", 128_000),
    (r"llama-?3-?[123](?!\d)", 128_000),
    (r"llama-?3", 8_192),
    (r"llama-?2", 4_096),

    # Mistral
    (r"mistral-large", 128_000),
    (r"mixtral-8x7b", 32_768),
    (r"mistral-7b", 32_768),

    # Cohere / AI21
    (r"command-r", 128_000),
    (r"jamba", 256_000),

    # DeepSeek / Qwen
    (r"deepseek", 128_000),
    (r"qwen-?3", 128_000),
    (r"qwen-?2-5", 128_000),

    # Google Gemini / Gemma
    (r"gemini-1-5-pro", 2_000_000),
    (r"gemini-[123]", 1_000_000),
    (r"gemma-?[23]", 8_192),

    # OpenAI families
    (r"gpt-5", 400_000),
    (r"gpt-4-1(?!\d)", 1_000_000),
    (r"gpt-4o", 128_000),
    (r"gpt-4-turbo", 128_000),
    (r"gpt-4", 8_192),
    (r"(?<![a-z0-9])o[34](?:-mini)?(?![a-z0-9])", 200_000),
    (r"gpt-oss", 128_000),
]

_KNOWN_CONTEXT: List[Tuple["re.Pattern[str]", int]] = [
    (re.compile(pattern, re.I), tokens) for pattern, tokens in _KNOWN_CONTEXT_PATTERNS
]


def known_context_length(model_name: Any) -> Optional[int]:
    """The documented context window of a well-known model family, or None."""
    if not model_name or not isinstance(model_name, str):
        return None
    normalized = model_name.replace(".", "-").replace("_", "-")
    for pattern, tokens in _KNOWN_CONTEXT:
        if pattern.search(normalized):
            return tokens
    return None


def lowest_context_by_name(rows: Any) -> Dict[str, int]:
    """Per model name, the SMALLEST context length among ``(name, context_length, ...)`` rows.

    The same model can sit on several nodes with different windows. The value
    ends up in upstream requests (``num_ctx``), so promising more than the
    smallest node can hold fails at runtime; promising less only leaves
    capacity unused.
    """
    lowest: Dict[str, int] = {}
    for row in rows:
        name, context_length = row[0], _positive_int(row[1])
        if name and context_length:
            lowest[name] = min(lowest[name], context_length) if name in lowest else context_length
    return lowest
