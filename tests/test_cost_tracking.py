"""A request's log row says which group and node served it and what it cost."""

from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

import app.background_tasks as bt
from app import request_facts
from app.models_db import (
    Credential,
    ModelPrice,
    ModelPriceBinding,
    OllamaNode,
    User,
    UserActivityLog,
)
from app.pricing import price_manager
from app.proxy import OllamaProxy
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, User.__table__, UserActivityLog.__table__,
        ModelPrice.__table__, ModelPriceBinding.__table__,
    ])
    monkeypatch.setattr(database, "async_session_maker", session_maker_for(adapter))

    async def no_cache(*a, **kw):
        return None

    monkeypatch.setattr(bt, "_update_daily_usage_cache", no_cache)
    price_manager._loaded = False
    yield adapter
    price_manager.index([], {})
    price_manager._loaded = False


async def _world(session):
    session.add(User(id=1, username="alice", token="t"))
    session.add_all([
        OllamaNode(id=1, name="openai", base_url="https://api.openai.com/v1", node_type="openai", is_active=True),
        OllamaNode(id=2, name="gpu", base_url="http://gpu-box:11434", node_type="ollama", is_active=True),
        OllamaNode(id=3, name="cursor", base_url="https://cursor.invalid", node_type="cursor", is_active=True),
    ])
    session.add_all([
        ModelPrice(id=1, provider_key="openai", model_key="gpt-4o", input_per_1m=Decimal("2.5"),
                   output_per_1m=Decimal("10"), cache_read_per_1m=Decimal("1.25"), source="models_dev"),
        ModelPrice(id=2, provider_key="", model_key="special", input_per_1m=Decimal("100"),
                   output_per_1m=Decimal("100")),
    ])
    session.add(ModelPriceBinding(node_id=1, model_name="bound-model", price_id=2))
    await session.commit()


def _log(model="gpt-4o", served="https://api.openai.com", **extra):
    return {"username": "alice", "model_name": model, "request_type": "chat/completions",
            "prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500, "status_code": 200,
            "served_base_url": served, **extra}


async def _rows(session):
    return list((await session.execute(select(UserActivityLog).order_by(UserActivityLog.id))).scalars().all())


# --- the log writer -------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_request_is_priced_by_the_node_that_served_it(session):
    await _world(session)

    await bt.process_batch([_log(model_group="fast")])

    (row,) = await _rows(session)
    assert (row.node_id, row.model_group, row.billing_mode) == (1, "fast", "usage")
    assert float(row.cost_usd) == pytest.approx(0.0025 + 0.005)
    assert (float(row.price_input_per_1m), float(row.price_output_per_1m)) == (2.5, 10.0)


@pytest.mark.asyncio
async def test_cached_prompt_tokens_are_charged_at_the_cache_price(session):
    await _world(session)

    await bt.process_batch([_log(cached_tokens=400)])

    (row,) = await _rows(session)
    assert row.cached_tokens == 400
    assert float(row.cost_usd) == pytest.approx((600 * 2.5 + 400 * 1.25 + 500 * 10) / 1_000_000)


@pytest.mark.asyncio
async def test_local_and_flat_nodes_cost_nothing_and_say_why(session):
    await _world(session)

    await bt.process_batch([_log("llama3", "http://gpu-box:11434"), _log("composer", "https://cursor.invalid")])

    local, flat = await _rows(session)
    assert (local.node_id, local.billing_mode, float(local.cost_usd)) == (2, "local", 0.0)
    assert (flat.node_id, flat.billing_mode, float(flat.cost_usd)) == (3, "flat", 0.0)


@pytest.mark.asyncio
async def test_a_model_without_a_price_is_left_unpriced_not_free(session):
    await _world(session)

    await bt.process_batch([_log("brand-new-model")])

    (row,) = await _rows(session)
    assert (row.node_id, row.cost_usd, row.billing_mode) == (1, None, None)


@pytest.mark.asyncio
async def test_a_binding_and_a_request_without_a_node(session):
    await _world(session)

    await bt.process_batch([_log("Bound-Model"), _log("special", None), _log("gpt-4o", None, status_code=404)])

    bound, any_provider, nowhere = await _rows(session)
    assert float(bound.cost_usd) == pytest.approx(0.15)
    assert (any_provider.node_id, float(any_provider.cost_usd)) == (None, pytest.approx(0.15))
    assert (nowhere.node_id, nowhere.cost_usd) == (None, None)  # the provider is unknown: no guess


@pytest.mark.asyncio
async def test_a_node_is_named_by_its_real_model_name_through_the_mapping(session, monkeypatch):
    from app.config import model_mapper

    await _world(session)
    monkeypatch.setattr(model_mapper, "get_real_model_name_for_node",
                        lambda name, node_id: "gpt-4o" if name == "house-chat" else name)

    await bt.process_batch([_log("house-chat")])

    assert float((await _rows(session))[0].cost_usd) == pytest.approx(0.0075)


@pytest.mark.asyncio
async def test_rows_are_written_even_when_prices_cannot_be_read(session, monkeypatch):
    await _world(session)

    async def broken():
        raise RuntimeError("price tables are gone")

    monkeypatch.setattr(price_manager, "ensure_loaded", broken)

    await bt.process_batch([_log(), _log("llama3", "http://gpu-box:11434")])

    rows = await _rows(session)
    assert len(rows) == 2 and all(row.cost_usd is None and row.total_tokens == 1500 for row in rows)


@pytest.mark.asyncio
async def test_a_cache_hit_costs_nothing_and_records_what_it_saved(session):
    await _world(session)
    saved = {"model": "gpt-4o", "prompt_tokens": 1000, "completion_tokens": 500,
             "served_base_url": "https://api.openai.com/v1"}

    await bt.process_batch([
        {**_log(served=None), "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
         "cache_status": "hit", "cache_saved": saved},
        _log(),
    ])

    hit, miss = await _rows(session)
    assert (hit.cache_status, float(hit.cost_usd), hit.node_id, hit.billing_mode) == ("hit", 0.0, None, "cache")
    assert float(hit.cost_saved_usd) == pytest.approx(0.0075)
    assert (miss.cache_status, miss.cost_saved_usd) == (None, None)


@pytest.mark.asyncio
async def test_a_hit_on_an_unpriced_model_saved_an_unknown_amount(session):
    await _world(session)

    await bt.process_batch([{**_log("brand-new-model", None), "cache_status": "hit",
                             "cache_saved": {"model": "brand-new-model", "prompt_tokens": 9,
                                             "served_base_url": "https://api.openai.com/v1"}}])

    (hit,) = await _rows(session)
    assert (float(hit.cost_usd), hit.cost_saved_usd) == (0.0, None)


# --- what the proxy notes for the log -------------------------------------------

@pytest.fixture
def queued(monkeypatch):
    logs = []

    async def queue(**kwargs):
        logs.append(kwargs)

    monkeypatch.setattr(bt, "queue_activity_log_async", queue)
    return logs


@pytest.mark.asyncio
async def test_group_node_and_cached_tokens_reach_the_log(queued, monkeypatch):
    from app.config import model_group_manager

    proxy = OllamaProxy()
    upstream = {"model": "big", "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                          "prompt_tokens_details": {"cached_tokens": 64}}}
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=upstream)))

    async def noop(*a, **kw):
        return None

    async def resolve_groups(data):
        return {**data, "model": "big"}

    async def select_node(model_name, **kw):
        return ("https://api.openai.com/v1", "key", "openai", None, False)

    monkeypatch.setattr(proxy, "_ensure_mappings_loaded", noop)
    monkeypatch.setattr(proxy, "_resolve_model_groups", resolve_groups)
    monkeypatch.setattr(proxy, "_select_node_url", select_node)
    monkeypatch.setattr(proxy, "_resolve_selected_node", noop)
    async def get_client(*a, **kw):
        return client

    async def unchanged(data, **kw):
        return data

    from app.services.system_prompt_service import system_prompt_service

    monkeypatch.setattr(proxy, "_get_http_client", get_client)
    monkeypatch.setattr(system_prompt_service, "apply_to_request", unchanged)
    monkeypatch.setattr(model_group_manager, "is_group", lambda name: name == "fast")
    monkeypatch.setattr(proxy, "_find_group_for_model", lambda name: "fast")

    async def enforce(*a, **kw):
        return None

    monkeypatch.setattr(proxy, "_enforce_auto_limits", enforce)

    await proxy.proxy_request(
        method="POST", endpoint="/v1/chat/completions", username="alice",
        data={"model": "fast", "messages": [{"role": "user", "content": "hi"}]})

    (log,) = queued
    assert (log["model_name"], log["model_group"]) == ("big", "fast")
    assert log["served_base_url"].startswith("https://api.openai.com")
    assert (log["prompt_tokens"], log["cached_tokens"]) == (100, 64)


def test_facts_of_one_request_do_not_leak_into_the_next():
    request_facts.start()
    request_facts.note(group="fast", served_base_url="http://a", cached_tokens=None)

    assert request_facts.get("group") == "fast" and request_facts.get("cached_tokens") is None

    request_facts.start()

    assert request_facts.get("group") is None and request_facts.get("served_base_url", "x") == "x"
