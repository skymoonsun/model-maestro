"""Context length and capabilities of a model, including models nobody mapped.

Most models on a node have no mapping row. Their context window used to be a
fixed default and their capabilities unknown. Now both are read from what the
node itself reports, with a table of well-known model families as the last
resort before the default.
"""

import pytest

from app.config import ModelMappingManager
from app.model_metadata import (
    context_length_from_openai_model,
    context_length_from_show,
    known_context_length,
)


# --- Ollama /api/show ---------------------------------------------------------

def test_context_length_is_read_from_the_architecture_key():
    show = {"model_info": {"general.architecture": "qwen3", "qwen3.context_length": 262144,
                           "llama.context_length": 4096}}

    assert context_length_from_show(show) == 262144


def test_any_context_length_key_is_accepted_when_the_architecture_is_unknown():
    assert context_length_from_show({"model_info": {"glm5.context_length": 131072}}) == 131072


@pytest.mark.parametrize("show", [
    {"model_info": {"llama.context_length": 0}},
    {"model_info": {"llama.context_length": -1}},
    {"model_info": {"llama.context_length": "many"}},
    {"model_info": {"general.architecture": "llama"}},
    {"model_info": None},
    {},
    None,
], ids=["zero", "negative", "not-a-number", "missing", "no-info", "empty", "none"])
def test_unusable_show_data_gives_no_context_length(show):
    assert context_length_from_show(show) is None


# --- OpenAI-compatible /models ------------------------------------------------

@pytest.mark.parametrize("field", ["max_model_len", "context_length", "max_input_tokens", "context_window"])
def test_context_length_is_read_from_whichever_field_the_provider_uses(field):
    assert context_length_from_openai_model({"id": "m", field: 131072}) == 131072


def test_numeric_text_is_accepted_and_junk_is_ignored():
    assert context_length_from_openai_model({"id": "m", "context_length": "8192"}) == 8192
    assert context_length_from_openai_model({"id": "m", "max_model_len": None, "context_window": 0}) is None
    assert context_length_from_openai_model({"id": "m"}) is None


# --- well-known model families ------------------------------------------------

@pytest.mark.parametrize("name, expected", [
    ("us.anthropic.claude-3-5-sonnet-20240620-v1:0", 200_000),
    ("anthropic/claude-3.5-sonnet", 200_000),
    ("claude-sonnet-4-5", 200_000),
    ("gpt-4o-mini", 128_000),
    ("gpt-4", 8_192),
    ("meta.llama3-1-70b-instruct-v1:0", 128_000),
    ("amazon.nova-pro-v1:0", 300_000),
    ("gemini-2.5-flash", 1_000_000),
])
def test_known_family_is_recognised_inside_provider_specific_names(name, expected):
    assert known_context_length(name) == expected


def test_unknown_model_has_no_known_context_length():
    assert known_context_length("my-own-finetune") is None
    assert known_context_length("") is None
    assert known_context_length(None) is None


# --- lookup order in the mapping manager --------------------------------------

def _manager(mappings=(), node_models=()):
    m = ModelMappingManager()
    m._index_rows([
        {"display_name": d, "real_name": r, "node_ids": [], "context_length": ctx, "capabilities": caps}
        for d, r, ctx, caps in mappings
    ])
    m._index_node_metadata(node_models)
    return m


def test_unmapped_model_gets_the_context_length_its_node_reports():
    m = _manager(node_models=[("qwen3:latest", 262144, ["completion", "tools"])])

    assert m.get_context_length("qwen3:latest") == 262144
    assert m.get_capabilities("qwen3:latest") == ["completion", "tools"]


def test_smallest_window_wins_when_nodes_disagree():
    # The value is sent upstream as num_ctx: promising more than the smallest
    # node can hold fails at runtime, promising less only wastes capacity.
    m = _manager(node_models=[("qwen3", 262144, None), ("qwen3", 32768, None), ("qwen3", 131072, None)])

    assert m.get_context_length("qwen3") == 32768


def test_value_set_on_the_mapping_wins_over_what_the_node_reports():
    m = _manager(
        mappings=[("qwen", "qwen3:cloud", 100_000, ["completion"])],
        node_models=[("qwen3:cloud", 262144, ["completion", "vision"])],
    )

    assert m.get_context_length("qwen") == 100_000
    assert m.get_context_length("qwen3:cloud") == 100_000
    assert m.get_capabilities("qwen") == ["completion"]


def test_mapping_without_values_falls_back_to_its_real_model_on_the_node():
    m = _manager(
        mappings=[("qwen", "qwen3:cloud", None, None)],
        node_models=[("qwen3:cloud", 262144, ["completion", "vision"])],
    )

    assert m.get_context_length("qwen") == 262144
    assert m.get_capabilities("qwen") == ["completion", "vision"]


def test_known_family_is_used_only_when_nothing_was_measured():
    m = _manager(node_models=[("gpt-4o", 64_000, None)])

    assert m.get_context_length("gpt-4o") == 64_000
    assert m.get_context_length("gpt-4o-mini") == 128_000


def test_known_family_is_found_through_the_real_name_of_a_mapping():
    m = _manager(mappings=[("fast", "us.anthropic.claude-3-5-sonnet-20240620-v1:0", None, None)])

    assert m.get_context_length("fast") == 200_000


def test_nothing_known_means_no_answer():
    m = _manager()

    assert m.get_context_length("my-own-finetune") is None
    assert m.get_capabilities("my-own-finetune") is None
    assert m.get_capabilities("gpt-4o") is None


def test_capabilities_come_from_the_first_node_that_reports_them():
    m = _manager(node_models=[("m", None, None), ("m", None, ["completion"]), ("m", None, ["completion", "vision"])])

    assert m.get_capabilities("m") == ["completion"]
