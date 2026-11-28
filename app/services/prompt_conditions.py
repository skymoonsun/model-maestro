"""Conditions on a system prompt: a pure all/any evaluator, no I/O.

A system prompt is aimed at a scope (user / node / group / model / mapping).
``conditions`` are a second filter on top of the scope match. No conditions
means "always applies", which is how every prompt behaved before conditions
existed.

Shape — one level of grouping, no nesting:

    {"match": "all",                       # between groups: all | any
     "groups": [{"match": "any",           # inside a group: all | any
                 "conditions": [{"source": "header", "key": "x-persona",
                                 "op": "equals", "value": "human"}]}]}

The context a request is evaluated against:

    {"headers": {lower-cased name: value}, "model": real name,
     "mapping": display name, "group": name or [names],
     "node": {"id", "name", "code"}, "user": username}
"""

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

VALID_SOURCES = ("header", "model", "mapping", "group", "node", "user")
VALID_OPS = ("equals", "not_equals", "contains", "not_contains", "regex", "exists", "not_exists")
_EXISTENCE_OPS = ("exists", "not_exists")
_VALID_MATCH = ("all", "any")

# A regex runs synchronously inside the request coroutine, and Python's ``re``
# has no timeout. The pattern is written by an admin but it is matched against
# a value the CLIENT controls (a header), so both lengths are bounded to keep
# pathological backtracking from stalling the event loop: the candidate is cut
# at evaluation time and an over-long pattern is refused at validation time.
_MAX_MATCH_VALUE_LEN = 4096
_MAX_REGEX_PATTERN_LEN = 512


def _source_values(source: str, key: Optional[str], context: Dict[str, Any]) -> List[str]:
    """The candidate values of a source in this request; empty when it is absent."""
    if source == "header":
        if not key:
            return []
        raw = (context.get("headers") or {}).get(str(key).strip().lower())
        return [str(raw)] if raw not in (None, "") else []

    if source == "node":
        node = context.get("node") or {}
        return [str(v) for v in (node.get("name"), node.get("code"), node.get("id")) if v not in (None, "")]

    raw = context.get(source)
    if isinstance(raw, (list, tuple)):
        # Several values at once — a model requested directly is a member of
        # every group that contains it.
        return [str(v) for v in raw if v not in (None, "")]
    return [str(raw)] if raw not in (None, "") else []


def _check(condition: Dict[str, Any], context: Dict[str, Any]) -> bool:
    source, op = condition.get("source"), condition.get("op")
    if source not in VALID_SOURCES or op not in VALID_OPS:
        return False

    values = [v[:_MAX_MATCH_VALUE_LEN] for v in _source_values(source, condition.get("key"), context)]
    if op == "exists":
        return bool(values)
    if op == "not_exists":
        return not values
    if not values:
        # An absent source fails EVERY comparison, the negative ones included:
        # "is not there" is what not_exists is for.
        return False

    raw_value = condition.get("value")
    if raw_value in (None, ""):
        return False
    value = str(raw_value)

    if op == "regex":
        try:
            pattern = re.compile(value)
        except re.error as exc:
            logger.warning(f"[PromptConditions] invalid regex {value!r}: {exc}")
            return False
        return any(pattern.search(v) for v in values)

    wanted = value.lower()
    if op == "equals":
        return any(v.lower() == wanted for v in values)
    if op == "not_equals":
        return all(v.lower() != wanted for v in values)
    if op == "contains":
        return any(wanted in v.lower() for v in values)
    return all(wanted not in v.lower() for v in values)  # not_contains


def evaluate(conditions: Optional[Dict[str, Any]], context: Dict[str, Any]) -> bool:
    """Do the conditions hold for this request? No conditions means yes."""
    if not conditions or not isinstance(conditions, dict):
        return True
    groups = conditions.get("groups")
    if not isinstance(groups, list) or not groups:
        return True

    results: List[bool] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        checks = [c for c in (group.get("conditions") or []) if isinstance(c, dict)] \
            if isinstance(group.get("conditions"), list) else []
        if not checks:
            continue  # an empty group decides nothing
        outcomes = [_check(c, context) for c in checks]
        any_in_group = str(group.get("match", "all")).lower() == "any"
        results.append(any(outcomes) if any_in_group else all(outcomes))

    if not results:
        return True
    return any(results) if str(conditions.get("match", "all")).lower() == "any" else all(results)


def validate(conditions: Any) -> List[str]:
    """Everything wrong with a conditions object; an empty list means it is valid."""
    if conditions is None:
        return []
    if not isinstance(conditions, dict):
        return ["conditions must be an object"]
    errors: List[str] = []
    if str(conditions.get("match", "all")).lower() not in _VALID_MATCH:
        errors.append("conditions.match must be 'all' or 'any'")

    groups = conditions.get("groups", [])
    if not isinstance(groups, list):
        return errors + ["conditions.groups must be a list"]

    for gi, group in enumerate(groups):
        if not isinstance(group, dict):
            errors.append(f"groups[{gi}] must be an object")
            continue
        if str(group.get("match", "all")).lower() not in _VALID_MATCH:
            errors.append(f"groups[{gi}].match must be 'all' or 'any'")
        checks = group.get("conditions", [])
        if not isinstance(checks, list):
            errors.append(f"groups[{gi}].conditions must be a list")
            continue
        for ci, condition in enumerate(checks):
            where = f"groups[{gi}].conditions[{ci}]"
            if not isinstance(condition, dict):
                errors.append(f"{where} must be an object")
                continue
            if "groups" in condition or "conditions" in condition:
                errors.append(f"{where}: nested groups are not supported")
                continue
            source, op = condition.get("source"), condition.get("op")
            if source not in VALID_SOURCES:
                errors.append(f"{where}.source must be one of: {', '.join(VALID_SOURCES)}")
            if op not in VALID_OPS:
                errors.append(f"{where}.op must be one of: {', '.join(VALID_OPS)}")
                continue
            if source == "header" and not str(condition.get("key") or "").strip():
                errors.append(f"{where}.key is required when source='header'")
            if op in _EXISTENCE_OPS:
                continue
            value = condition.get("value")
            if value is None or str(value) == "":
                errors.append(f"{where}.value is required for op='{op}'")
            elif op == "regex":
                if len(str(value)) > _MAX_REGEX_PATTERN_LEN:
                    errors.append(
                        f"{where}.value regex pattern too long (max {_MAX_REGEX_PATTERN_LEN} chars)"
                    )
                else:
                    try:
                        re.compile(str(value))
                    except re.error as exc:
                        errors.append(f"{where}.value is not a valid regex: {exc}")
    return errors


def normalize(conditions: Any) -> Optional[Dict[str, Any]]:
    """The conditions as they are stored: empty structures become None, unknown keys are dropped."""
    if not conditions or not isinstance(conditions, dict):
        return None
    groups_out = []
    for group in conditions.get("groups") or []:
        if not isinstance(group, dict):
            continue
        checks_out = []
        for condition in group.get("conditions") or []:
            if not isinstance(condition, dict):
                continue
            item = {"source": condition.get("source"), "op": condition.get("op")}
            key = str(condition.get("key") or "").strip()
            if key:
                item["key"] = key
            # exists / not_exists compare nothing; a value stored with them
            # would show up in every version snapshot without ever meaning anything.
            if item["op"] not in _EXISTENCE_OPS and condition.get("value") not in (None, ""):
                item["value"] = str(condition["value"])
            checks_out.append(item)
        if checks_out:
            groups_out.append({"match": str(group.get("match", "all")).lower(), "conditions": checks_out})
    if not groups_out:
        return None
    return {"match": str(conditions.get("match", "all")).lower(), "groups": groups_out}


_OP_LABELS = {
    "equals": "=", "not_equals": "≠", "contains": "contains", "not_contains": "not contains",
    "regex": "matches", "exists": "exists", "not_exists": "not exists",
}


def _describe_one(condition: Dict[str, Any]) -> str:
    source = condition.get("source")
    label = f"{source} {condition['key']}" if source == "header" and condition.get("key") else str(source)
    op = _OP_LABELS.get(condition.get("op"), str(condition.get("op")))
    if condition.get("op") in _EXISTENCE_OPS:
        return f"{label} {op}"
    return f"{label} {op} {condition.get('value')}"


def describe(conditions: Any) -> str:
    """A one-line summary, e.g. ``header x-persona = human AND group = fast``."""
    normalized = normalize(conditions)
    if not normalized:
        return ""
    several = len(normalized["groups"]) > 1
    parts = []
    for group in normalized["groups"]:
        joiner = " OR " if group["match"] == "any" else " AND "
        text = joiner.join(_describe_one(c) for c in group["conditions"])
        parts.append(f"({text})" if several and len(group["conditions"]) > 1 else text)
    return (" OR " if normalized["match"] == "any" else " AND ").join(parts)
