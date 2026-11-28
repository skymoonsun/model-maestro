"""Conditions decide whether a system prompt applies to a request.

A prompt is aimed at a scope (user, node, group, model, mapping). Conditions
are a second filter on top of that: groups of checks on the request — its
headers, model, group, node or user — combined with all/any.
"""

import pytest

from app.services.prompt_conditions import describe, evaluate, normalize, validate

CONTEXT = {
    "headers": {"x-persona": "Human", "user-agent": "curl/8.4"},
    "model": "qwen3:cloud",
    "mapping": "qwen",
    "group": "fast-models",
    "node": {"id": 7, "name": "main-server", "code": "trmix"},
    "user": "alice",
}


def _one(source, op, value=None, key=None, context=CONTEXT):
    condition = {"source": source, "op": op}
    if value is not None:
        condition["value"] = value
    if key is not None:
        condition["key"] = key
    return evaluate({"match": "all", "groups": [{"match": "all", "conditions": [condition]}]}, context)


# --- no conditions ------------------------------------------------------------

@pytest.mark.parametrize("conditions", [None, {}, {"match": "all", "groups": []},
                                        {"groups": [{"conditions": []}]}])
def test_prompt_without_conditions_always_applies(conditions):
    assert evaluate(conditions, CONTEXT) is True


# --- operators ----------------------------------------------------------------

def test_equals_ignores_case():
    assert _one("header", "equals", "human", key="X-Persona") is True
    assert _one("header", "equals", "robot", key="x-persona") is False


def test_not_equals():
    assert _one("user", "not_equals", "bob") is True
    assert _one("user", "not_equals", "ALICE") is False


def test_contains_and_not_contains():
    assert _one("model", "contains", "QWEN") is True
    assert _one("model", "not_contains", "llama") is True
    assert _one("model", "not_contains", "cloud") is False


def test_regex_searches_the_value_as_written():
    assert _one("header", "regex", r"^curl/\d+", key="user-agent") is True
    assert _one("header", "regex", r"^CURL", key="user-agent") is False


def test_invalid_regex_never_matches():
    assert _one("model", "regex", "(") is False


def test_exists_and_not_exists():
    assert _one("header", "exists", key="x-persona") is True
    assert _one("header", "exists", key="x-missing") is False
    assert _one("header", "not_exists", key="x-missing") is True
    assert _one("header", "not_exists", key="x-persona") is False


def test_a_missing_source_fails_every_comparison_even_the_negative_ones():
    # "not present" is said with not_exists; not_equals on nothing is not a match.
    assert _one("header", "not_equals", "x", key="x-missing") is False
    assert _one("header", "not_contains", "x", key="x-missing") is False
    assert _one("group", "equals", "g", context={}) is False


def test_node_matches_by_name_code_or_id():
    assert _one("node", "equals", "main-server") is True
    assert _one("node", "equals", "TRMIX") is True
    assert _one("node", "equals", "7") is True
    assert _one("node", "not_equals", "trmix") is False
    assert _one("node", "not_equals", "other") is True


def test_a_source_with_several_values_matches_on_any_and_excludes_on_all():
    context = {"group": ["fast-models", "vision-models"]}

    assert _one("group", "equals", "vision-models", context=context) is True
    assert _one("group", "not_equals", "vision-models", context=context) is False
    assert _one("group", "not_equals", "other", context=context) is True


def test_unknown_source_or_operator_never_matches():
    assert _one("planet", "equals", "x") is False
    assert _one("model", "sounds_like", "x") is False


def test_comparison_without_a_value_never_matches():
    assert _one("model", "equals", "") is False
    assert _one("model", "contains") is False


def test_only_the_first_part_of_a_very_long_value_is_examined():
    context = {"headers": {"x-big": "a" * 5000 + "needle"}}

    assert _one("header", "contains", "needle", key="x-big", context=context) is False
    assert _one("header", "contains", "aaa", key="x-big", context=context) is True


# --- combining ----------------------------------------------------------------

def _group(match, *checks):
    return {"match": match, "conditions": [
        {"source": "user", "op": "equals", "value": value} for value in checks
    ]}


def test_all_inside_a_group_needs_every_check():
    assert evaluate({"groups": [_group("all", "alice", "alice")]}, CONTEXT) is True
    assert evaluate({"groups": [_group("all", "alice", "bob")]}, CONTEXT) is False


def test_any_inside_a_group_needs_one_check():
    assert evaluate({"groups": [_group("any", "bob", "alice")]}, CONTEXT) is True
    assert evaluate({"groups": [_group("any", "bob", "carol")]}, CONTEXT) is False


def test_groups_are_combined_with_all_by_default():
    conditions = {"groups": [_group("all", "alice"), _group("all", "bob")]}

    assert evaluate(conditions, CONTEXT) is False
    assert evaluate({**conditions, "match": "any"}, CONTEXT) is True


def test_an_empty_group_does_not_decide_anything():
    conditions = {"match": "all", "groups": [{"match": "all", "conditions": []}, _group("all", "alice")]}

    assert evaluate(conditions, CONTEXT) is True


# --- validation ---------------------------------------------------------------

def _errors(condition):
    return validate({"match": "all", "groups": [{"match": "all", "conditions": [condition]}]})


def test_well_formed_conditions_have_no_errors():
    assert validate(None) == []
    assert _errors({"source": "header", "key": "x-persona", "op": "equals", "value": "human"}) == []
    assert _errors({"source": "header", "key": "x-persona", "op": "exists"}) == []


@pytest.mark.parametrize("condition, fragment", [
    ({"source": "planet", "op": "equals", "value": "x"}, "source"),
    ({"source": "model", "op": "sounds_like", "value": "x"}, "op"),
    ({"source": "header", "op": "equals", "value": "x"}, "key"),
    ({"source": "model", "op": "equals"}, "value"),
    ({"source": "model", "op": "regex", "value": "("}, "regex"),
    ({"source": "model", "op": "regex", "value": "a" * 600}, "too long"),
    ({"source": "model", "op": "equals", "value": "x", "groups": []}, "nested"),
], ids=["source", "operator", "header-key", "value", "bad-regex", "long-regex", "nested"])
def test_malformed_condition_is_reported(condition, fragment):
    errors = _errors(condition)

    assert errors and fragment in " ".join(errors)


def test_malformed_structure_is_reported():
    assert validate("x") == ["conditions must be an object"]
    assert validate({"match": "some", "groups": []})
    assert validate({"groups": "x"})
    assert validate({"groups": ["x"]})
    assert validate({"groups": [{"match": "some", "conditions": []}]})
    assert validate({"groups": [{"conditions": "x"}]})


def test_the_workspace_source_does_not_exist_here():
    assert _errors({"source": "workspace", "op": "equals", "value": "x"})


# --- normalisation ------------------------------------------------------------

def test_empty_conditions_are_stored_as_nothing():
    assert normalize(None) is None
    assert normalize({}) is None
    assert normalize({"match": "any", "groups": [{"match": "all", "conditions": []}]}) is None


def test_normalised_conditions_keep_only_what_matters():
    raw = {"match": "ANY", "groups": [{"conditions": [
        {"source": "header", "key": " x-persona ", "op": "equals", "value": "human", "junk": 1},
        {"source": "user", "op": "exists", "value": "ignored"},
    ]}]}

    assert normalize(raw) == {"match": "any", "groups": [{"match": "all", "conditions": [
        {"source": "header", "op": "equals", "key": "x-persona", "value": "human"},
        {"source": "user", "op": "exists"},
    ]}]}


# --- description --------------------------------------------------------------

def test_conditions_are_described_in_words():
    conditions = {"match": "any", "groups": [
        {"match": "all", "conditions": [
            {"source": "header", "key": "x-persona", "op": "equals", "value": "human"},
            {"source": "group", "op": "not_equals", "value": "batch"},
        ]},
        {"match": "all", "conditions": [{"source": "user", "op": "exists"}]},
    ]}

    assert describe(conditions) == "(header x-persona = human AND group ≠ batch) OR user exists"
    assert describe(None) == ""
