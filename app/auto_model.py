"""The ``auto`` strategy of a model group.

A short, ordered list of rules picks the member by what the request looks
like — the simple alternative to drawing a flow:

    [{"condition": "is_vision", "target_model": "vision-member"},
     {"condition": "input_tokens_gte", "value": 8000, "target_model": "big-context-member"}]

The first rule that matches AND names an active member wins; when none does,
the group falls back to its priority order. Two limits can guard the group:
a ceiling on the input size of one request, and a number of requests per user
per day.

The rule logic is pure. The daily counter lives in Redis.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# No tokenizer is available in the gateway, so input size is an estimate:
# good enough to pick a model by size and to refuse obviously oversized input.
_CHARS_PER_TOKEN = 4

CONDITION_INPUT_TOKENS_GTE = "input_tokens_gte"
CONDITION_IS_VISION = "is_vision"
VALID_CONDITIONS = (CONDITION_INPUT_TOKENS_GTE, CONDITION_IS_VISION)


def _text_parts(content: Any) -> Iterator[str]:
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                yield part
            elif isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                yield part["text"]


def estimate_input_tokens(request_data: Any) -> int:
    """Roughly how many tokens the request's input is. Images count for nothing; never raises."""
    if not isinstance(request_data, dict):
        return 0
    chars = 0
    messages = request_data.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict):
                chars += sum(len(text) for text in _text_parts(message.get("content")))
    for field in ("prompt", "system"):  # /api/generate
        if isinstance(request_data.get(field), str):
            chars += len(request_data[field])
    return chars // _CHARS_PER_TOKEN


def has_vision(request_data: Any) -> bool:
    """Does the request carry an image, in the OpenAI or the Ollama message format?"""
    messages = request_data.get("messages") if isinstance(request_data, dict) else None
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        if isinstance(message.get("images"), list) and message["images"]:
            return True
        content = message.get("content")
        if isinstance(content, list) and any(
            isinstance(part, dict) and part.get("type") in ("image_url", "image") for part in content
        ):
            return True
    return False


def evaluate_auto_rules(
    rules: Optional[List[Dict[str, Any]]],
    active_member_names: List[str],
    request_data: Optional[Dict[str, Any]],
) -> Optional[Tuple[int, str]]:
    """The first rule that matches the request and names an active member.

    Returns ``(index of the rule, target member)`` or None when no rule
    decides; the caller then uses the group's priority order.
    """
    if not rules:
        return None
    tokens = estimate_input_tokens(request_data)
    vision = has_vision(request_data)
    active = set(active_member_names)
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or rule.get("target_model") not in active:
            continue
        condition = rule.get("condition")
        if condition == CONDITION_IS_VISION and vision:
            return index, rule["target_model"]
        if condition == CONDITION_INPUT_TOKENS_GTE:
            try:
                threshold = int(rule.get("value"))
            except (TypeError, ValueError):
                continue
            if tokens >= threshold:
                return index, rule["target_model"]
    return None


def validate_auto_rules(rules: Any) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Check rules as an admin sent them.

    Returns ``(rules in their stored form, problems)``. A malformed rule is a
    problem to report, never something to drop quietly: the admin would
    believe a rule exists that was not saved.
    """
    if rules is None:
        return [], []
    if not isinstance(rules, list):
        return [], ["auto_rules must be a list"]
    cleaned: List[Dict[str, Any]] = []
    errors: List[str] = []
    for index, rule in enumerate(rules):
        where = f"auto_rules[{index}]"
        if not isinstance(rule, dict):
            errors.append(f"{where} must be an object")
            continue
        condition, target = rule.get("condition"), rule.get("target_model")
        problems = []
        if condition not in VALID_CONDITIONS:
            problems.append(f"{where}.condition must be one of: {', '.join(VALID_CONDITIONS)}")
        if not isinstance(target, str) or not target:
            problems.append(f"{where}.target_model is required")
        entry: Dict[str, Any] = {"condition": condition, "target_model": target}
        if condition == CONDITION_INPUT_TOKENS_GTE:
            try:
                entry["value"] = int(rule.get("value"))
                if entry["value"] < 0:
                    raise ValueError
            except (TypeError, ValueError):
                problems.append(f"{where}.value must be a non-negative number of tokens")
        if problems:
            errors.extend(problems)
        else:
            cleaned.append(entry)
    return ([] if errors else cleaned), errors


def _daily_key(username: str, group_name: str, day: str) -> str:
    # The day is part of the NAME, so one INCR both finds today and counts.
    return f"auto_model_daily:{username}:{group_name}:{day}"


async def within_daily_cap(username: str, group_name: str, cap: Optional[int]) -> bool:
    """Count one request of a user against a group's daily cap; False when the cap is used up.

    Without Redis the cap cannot be counted and the request is allowed: a
    limit must not take the gateway down.

    The counter deliberately has NO expiry. With an eviction policy that
    removes only keys that have one (``volatile-*``), a counter with a TTL
    could be evicted under memory pressure — and a full Redis would quietly
    reset everyone's allowance. Yesterday's key is deleted instead, so at
    most one stale key per (user, group) is ever left behind.
    """
    if not cap or cap <= 0:
        return True
    try:
        from app import redis as redis_module

        manager = redis_module.redis_manager
        client = getattr(manager, "redis_client", None) if manager is not None else None
        if client is None:
            return True
        now = datetime.now(timezone.utc)
        count = await client.incr(_daily_key(username, group_name, now.strftime("%Y-%m-%d")))
        await client.delete(_daily_key(username, group_name, (now - timedelta(days=1)).strftime("%Y-%m-%d")))
        return int(count) <= cap
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[AutoModel] daily cap could not be counted (request allowed): {exc}")
        return True
