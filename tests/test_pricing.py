"""What a request cost: finding the price of a model on a node, and the arithmetic."""

from decimal import Decimal

import pytest

from app.pricing import (
    Price,
    PriceManager,
    billing_mode_for_node,
    cached_tokens_from_usage,
    compute_cost,
    model_key_candidates,
    prices_from_catalog,
    provider_key_for_node,
)


def _price(price_id, provider, model, inp="1", out="2", cache_read=None, billing_mode="usage", source="manual"):
    return Price(
        id=price_id, provider_key=provider, model_key=model,
        input_per_1m=Decimal(inp) if inp is not None else None,
        output_per_1m=Decimal(out) if out is not None else None,
        cache_read_per_1m=Decimal(cache_read) if cache_read is not None else None,
        billing_mode=billing_mode, source=source,
    )


def _node(node_id=1, node_type="openai", service_key=None, base_url="https://api.openai.com/v1"):
    return {"node_id": node_id, "node_type": node_type, "service_key": service_key, "base_url": base_url}


# --- which provider a node is ---------------------------------------------------

@pytest.mark.parametrize("node_type, service_key, base_url, expected", [
    ("openai", "anthropic", "https://anything.example", "anthropic"),
    ("openai", "together", None, "togetherai"),
    ("openai", "fireworks", None, "fireworks-ai"),
    ("bedrock", "bedrock", None, "amazon-bedrock"),
    ("bedrock", None, "https://bedrock-runtime.us-east-1.amazonaws.com", "amazon-bedrock"),
    ("openai", None, "https://api.openai.com/v1", "openai"),
    ("openai", None, "https://API.DeepInfra.com/v1/openai", "deepinfra"),
    ("vllm", None, "https://integrate.api.nvidia.com", "nvidia"),
    ("openai", "custom", "https://llm.internal:8443/v1", "llm.internal"),
    ("openai", None, "https://llm.internal:8443/v1", "llm.internal"),
    ("ollama", None, "http://gpu-box:11434", "ollama"),
    ("vllm", None, "http://gpu-box:8000", "vllm"),
    ("cursor", None, None, "cursor"),
], ids=["service", "together", "fireworks", "bedrock-service", "bedrock-type", "host", "host-case",
        "vllm-on-a-known-host", "custom-service", "unknown-host", "ollama", "vllm", "cursor"])
def test_provider_of_a_node(node_type, service_key, base_url, expected):
    assert provider_key_for_node(node_type, service_key, base_url) == expected


def test_nodes_that_are_not_billed_per_token():
    assert billing_mode_for_node("ollama", "http://gpu-box:11434") == "local"
    assert billing_mode_for_node("vllm", "http://gpu-box:8000") == "local"
    assert billing_mode_for_node("vllm", "https://integrate.api.nvidia.com") is None  # a paid API behind vllm
    assert billing_mode_for_node("antigravity", None) == "flat"
    assert billing_mode_for_node("cursor", None) == "flat"
    assert billing_mode_for_node("openai", "https://api.openai.com/v1") is None


# --- which names a model may be priced under ------------------------------------

def test_model_names_tried_in_the_catalog():
    assert model_key_candidates(" OpenAI/GPT-4o ") == ["openai/gpt-4o", "gpt-4o"]
    assert model_key_candidates("gpt-4o") == ["gpt-4o"]
    assert model_key_candidates("") == [] and model_key_candidates(None) == []


def test_a_tag_is_part_of_the_name():
    # "x:free" is not "x": pricing one as the other would invent or lose a cost.
    assert model_key_candidates("liquid/lfm-3:free") == ["liquid/lfm-3:free", "lfm-3:free"]


# --- finding the price ----------------------------------------------------------

@pytest.fixture
def prices():
    manager = PriceManager()
    manager.index(
        [
            _price(1, "openai", "gpt-4o", "2.5", "10", source="models_dev"),
            _price(2, "anthropic", "claude", "3", "15", cache_read="0.3", source="models_dev"),
            _price(3, "", "house-model", "1", "1"),
            _price(4, "openrouter", "openai/gpt-4o", "2.6", "10.4", source="models_dev"),
            _price(5, "ollama", "llama3", "0.1", "0.1", source="models_dev"),
            _price(6, "vllm", "qwen", "0.2", "0.2"),
            _price(7, "", "special-deal", "0.5", "0.5"),
        ],
        bindings={(9, "gpt-4o"): 7},
    )
    return manager


def test_price_of_the_nodes_own_provider_is_used(prices):
    price, reason = prices.resolve(["gpt-4o"], _node())

    assert (price.id, reason) == (1, "catalog")


def test_another_providers_price_is_not_borrowed(prices):
    price, reason = prices.resolve(["claude"], _node())

    assert (price, reason) == (None, "unpriced")


def test_a_price_for_any_provider_applies_where_the_provider_has_none(prices):
    assert prices.resolve(["house-model"], _node())[0].id == 3
    assert prices.resolve(["house-model"], _node(service_key="anthropic"))[1] == "any_provider"


def test_every_name_the_model_goes_by_is_tried(prices):
    # the log has the display name; the node knows the model under its real name
    price, _ = prices.resolve(["fast-chat", "OpenAI/GPT-4o"], _node(service_key="openrouter"))

    assert price.id == 4


def test_a_vendor_prefix_is_dropped_when_the_full_name_is_not_priced(prices):
    assert prices.resolve(["openai/gpt-4o"], _node())[0].id == 1


def test_a_binding_decides_before_anything_else(prices):
    price, reason = prices.resolve(["gpt-4o"], _node(node_id=9))

    assert (price.id, reason) == (7, "bound")


def test_a_local_node_is_free_unless_an_admin_priced_it(prices):
    ollama = _node(node_type="ollama", base_url="http://gpu-box:11434")
    vllm = _node(node_type="vllm", base_url="http://gpu-box:8000")

    assert prices.resolve(["llama3"], ollama) == (None, "local")  # a catalog row is not an admin's decision
    assert prices.resolve(["qwen"], vllm)[0].id == 6
    assert prices.resolve(["house-model"], ollama) == (None, "local")


def test_flat_rate_and_unknown_nodes(prices):
    assert prices.resolve(["anything"], _node(node_type="cursor", base_url=None)) == (None, "flat")
    assert prices.resolve(["gpt-4o"], None) == (None, "unpriced")
    assert prices.resolve(["house-model"], None)[0].id == 3


def test_reindexing_replaces_what_was_known(prices):
    prices.index([_price(1, "openai", "gpt-4o", "9", "9")], bindings={})

    assert prices.resolve(["gpt-4o"], _node())[0].input_per_1m == Decimal("9")
    assert prices.resolve(["house-model"], _node()) == (None, "unpriced")
    assert prices.get(1).model_key == "gpt-4o" and prices.get(3) is None


# --- the arithmetic -------------------------------------------------------------

def test_cost_is_tokens_times_the_price_per_million():
    price = _price(1, "openai", "m", "2.5", "10")

    assert compute_cost(1_000_000, 500_000, price) == Decimal("7.5")
    assert compute_cost(1000, 0, price) == Decimal("0.0025")
    assert compute_cost(0, 0, price) == Decimal("0")


def test_cached_input_is_charged_at_its_own_price():
    price = _price(1, "anthropic", "m", "3", "15", cache_read="0.3")

    # 1M input of which 400k were read from the provider's cache
    assert compute_cost(1_000_000, 0, price, cached_tokens=400_000) == Decimal("1.92")
    # more cached than sent cannot be: it is capped
    assert compute_cost(100, 0, price, cached_tokens=10_000) == Decimal("0.00003")


def test_cached_input_costs_the_normal_price_when_none_is_set_for_it():
    price = _price(1, "openai", "m", "2", "8")

    assert compute_cost(1_000_000, 0, price, cached_tokens=400_000) == Decimal("2")


def test_a_price_with_a_missing_side_charges_nothing_for_it():
    assert compute_cost(1_000_000, 1_000_000, _price(1, "p", "m", "2", None)) == Decimal("2")
    assert compute_cost(1_000_000, 1_000_000, _price(1, "p", "embed", None, None)) == Decimal("0")


def test_flat_and_local_prices_cost_nothing_per_request():
    assert compute_cost(10**6, 10**6, _price(1, "p", "m", "2", "8", billing_mode="flat")) == Decimal("0")
    assert compute_cost(10**6, 10**6, None) is None


# --- cached tokens as providers report them -------------------------------------

@pytest.mark.parametrize("usage, expected", [
    ({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40}}, 40),
    ({"input_tokens": 100, "input_tokens_details": {"cached_tokens": 7}}, 7),
    ({"cache_read_input_tokens": 25}, 25),
    ({"prompt_cache_hit_tokens": 12}, 12),
    ({"prompt_tokens": 100}, None),
    ({"prompt_tokens_details": {"cached_tokens": "many"}}, None),
    ({"prompt_tokens_details": None}, None),
    (None, None),
], ids=["openai", "responses", "anthropic", "deepseek", "none", "garbage", "null-details", "no-usage"])
def test_cached_tokens_are_read_from_a_usage_block(usage, expected):
    assert cached_tokens_from_usage(usage) == expected


# --- reading a public price catalog ---------------------------------------------

def test_catalog_rows_become_prices_per_provider_and_model():
    catalog = {
        "openai": {"id": "openai", "name": "OpenAI", "models": {
            "gpt-4o": {"id": "gpt-4o", "name": "GPT-4o", "cost": {"input": 2.5, "output": 10, "cache_read": 1.25}},
            "no-cost": {"id": "no-cost", "name": "Preview"},
            "free": {"id": "free", "cost": {"input": 0, "output": 0}},
        }},
        "broken": {"models": "nope"},
        "also-broken": "nope",
    }

    rows = prices_from_catalog(catalog)

    assert rows == [
        {"provider_key": "openai", "model_key": "gpt-4o", "display_name": "GPT-4o",
         "input_per_1m": Decimal("2.5"), "output_per_1m": Decimal("10"),
         "cache_read_per_1m": Decimal("1.25"), "cache_write_per_1m": None},
        {"provider_key": "openai", "model_key": "free", "display_name": None,
         "input_per_1m": Decimal("0"), "output_per_1m": Decimal("0"),
         "cache_read_per_1m": None, "cache_write_per_1m": None},
    ]


def test_a_catalog_that_is_not_a_catalog_gives_nothing():
    assert prices_from_catalog(["x"]) == [] and prices_from_catalog(None) == []
