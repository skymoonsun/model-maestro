"""Routing by what a request is about.

A group can define categories ("code", "legal" ...). A flow's ``content``
router asks a classifier model which category the request belongs to; its
``semantic`` router compares embeddings instead. Either way the answer is a
category name, and the router follows the edge for it.

Only the LAST user message is looked at. Everything here degrades to "no
category" instead of failing: the router then takes its default edge.
"""

import logging
import math
import re
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional, Tuple

from app import internal_calls

logger = logging.getLogger(__name__)

_CLASSIFIER_PROMPT = (
    "You are a routing classifier. Read the user's message and choose the single "
    "best-matching category from this list:\n"
    "{categories}\n\n"
    "Reply with ONLY one category name from: {names}. "
    "No punctuation, no explanation, just the category name."
)

_THINKING_BLOCK = re.compile(r"<think>.*?</think>", re.S | re.I)

# Category texts are stable, so their vectors are kept: (embedding model, text) -> vector.
_MAX_CACHED_VECTORS = 512
_category_vectors: Dict[Tuple[str, str], List[float]] = {}

Ask = Callable[[str, List[Dict[str, Any]], float], Awaitable[Optional[str]]]
Embed = Callable[[str, str, float], Awaitable[Optional[List[float]]]]


def _text_parts(content: Any) -> Iterator[str]:
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                yield part
            elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                yield part["text"]


def last_user_text(request_data: Optional[Dict[str, Any]]) -> str:
    """The text of the most recent user message, or ''."""
    messages = (request_data or {}).get("messages")
    if not isinstance(messages, list):
        return ""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            return "".join(_text_parts(message.get("content"))).strip()
    return ""


def category_names(categories: Any) -> List[str]:
    """The names of a group's categories, in order."""
    return [
        str(c["name"]).strip() for c in (categories or [])
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]


def validate_categories(raw: Any) -> Tuple[List[Dict[str, str]], List[str]]:
    """Check categories as an admin sent them; returns ``(stored form, problems)``."""
    if raw is None:
        return [], []
    if not isinstance(raw, list):
        return [], ["content_categories must be a list"]
    cleaned: List[Dict[str, str]] = []
    errors: List[str] = []
    seen: set = set()
    for index, category in enumerate(raw):
        where = f"content_categories[{index}]"
        if not isinstance(category, dict):
            errors.append(f"{where} must be an object")
            continue
        name = str(category.get("name") or "").strip()
        if not name:
            errors.append(f"{where}.name is required")
            continue
        if name.casefold() in seen:
            errors.append(f"{where}.name '{name}' is a duplicate")
            continue
        seen.add(name.casefold())
        cleaned.append({"name": name, "description": str(category.get("description") or "").strip()})
    return ([] if errors else cleaned), errors


# --- by a classifier model ----------------------------------------------------

def classifier_messages(categories: List[Dict[str, Any]], user_text: str) -> List[Dict[str, str]]:
    """The system and user message that make a model answer with one category name."""
    lines = []
    for category in categories:
        name = str(category.get("name") or "").strip()
        description = str(category.get("description") or "").strip()
        if name:
            lines.append(f"- {name}: {description}" if description else f"- {name}")
    system = _CLASSIFIER_PROMPT.format(
        categories="\n".join(lines), names=", ".join(category_names(categories)))
    return [{"role": "system", "content": system}, {"role": "user", "content": user_text}]


def match_category(answer: Optional[str], names: List[str]) -> Optional[str]:
    """The category a classifier's answer names, or None.

    The whole answer (case-insensitively) if it is a name; otherwise the
    longest name that appears in it as a whole word, for a model that could
    not keep to one word. What a model wrote while thinking is ignored.
    """
    label = _THINKING_BLOCK.sub("", answer or "").strip().casefold()
    if not label:
        return None
    for name in names:
        if name.casefold() == label:
            return name
    best: Optional[str] = None
    for name in names:
        if re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", label) and (
            best is None or len(name) > len(best)
        ):
            best = name
    return best


async def classify_by_content(
    model: Optional[str],
    categories: List[Dict[str, Any]],
    request_data: Optional[Dict[str, Any]],
    timeout: float,
    ask: Ask = internal_calls.chat_text,
) -> Optional[str]:
    """Ask ``model`` which category the request's last user message belongs to."""
    text = last_user_text(request_data)
    names = category_names(categories)
    if not model or not names or not text:
        return None
    try:
        answer = await ask(model, classifier_messages(categories, text), timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ContentRouting] classifier failed: {exc}")
        return None
    return match_category(answer, names)


# --- by meaning ---------------------------------------------------------------

def cosine(a: Optional[List[float]], b: Optional[List[float]]) -> float:
    """Cosine similarity; -1.0 for empty, zero or mismatched vectors."""
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return -1.0
    return dot / (norm_a * norm_b)


def category_text(category: Dict[str, Any]) -> str:
    """What is embedded to stand for a category: ``name: description``."""
    name = str(category.get("name") or "").strip()
    description = str(category.get("description") or "").strip()
    return f"{name}: {description}" if description else name


def best_category(
    user_vector: Optional[List[float]],
    vectors: Dict[str, List[float]],
    threshold: Optional[float] = None,
) -> Optional[Tuple[str, float]]:
    """``(category, similarity)`` of the nearest category, or None when it is not near enough."""
    best_name, best_score = None, -2.0
    for name, vector in vectors.items():
        score = cosine(user_vector, vector)
        if score > best_score:
            best_name, best_score = name, score
    if best_name is None or best_score <= -1.0:
        return None
    if threshold is not None and best_score < threshold:
        return None
    return best_name, best_score


async def classify_by_meaning(
    model: Optional[str],
    categories: List[Dict[str, Any]],
    request_data: Optional[Dict[str, Any]],
    timeout: float,
    threshold: Optional[float] = None,
    embed: Embed = internal_calls.embed,
) -> Optional[Tuple[str, float]]:
    """The category whose description is nearest in meaning to the request's last user message."""
    text = last_user_text(request_data)
    if not model or not text or not category_names(categories):
        return None
    try:
        user_vector = await embed(model, text, timeout)
        if not user_vector:
            return None
        vectors: Dict[str, List[float]] = {}
        for category in categories:
            name = str(category.get("name") or "").strip() if isinstance(category, dict) else ""
            if not name:
                continue
            key = (model, category_text(category))
            vector = _category_vectors.get(key)
            if vector is None:
                vector = await embed(model, key[1], timeout)
                if vector:
                    while len(_category_vectors) >= _MAX_CACHED_VECTORS:
                        _category_vectors.pop(next(iter(_category_vectors)))
                    _category_vectors[key] = vector
            if vector:
                vectors[name] = vector
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ContentRouting] embedding failed: {exc}")
        return None
    return best_category(user_vector, vectors, threshold)
