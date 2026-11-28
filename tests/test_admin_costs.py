"""Admin API for prices and for what the gateway's traffic cost."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin_costs
from app.models_db import (
    AuditLog,
    Credential,
    ModelPrice,
    ModelPriceBinding,
    OllamaNode,
    User,
    UserActivityLog,
)
from app.pricing import price_manager
from tests._sqlite_session import open_sqlite_session, session_maker_for

NOW = datetime.now(timezone.utc).replace(microsecond=0)
OPENAI = {"node_id": 1, "node_type": "openai", "service_key": None, "base_url": "https://api.openai.com/v1"}


@pytest.fixture
def session(monkeypatch):
    import app.database as database

    adapter = open_sqlite_session([
        Credential.__table__, OllamaNode.__table__, User.__table__, UserActivityLog.__table__,
        ModelPrice.__table__, ModelPriceBinding.__table__, AuditLog.__table__,
    ])
    maker = session_maker_for(adapter)
    monkeypatch.setattr(admin_costs, "async_session_maker", maker)
    monkeypatch.setattr(database, "async_session_maker", maker)
    price_manager._loaded = False
    yield adapter
    price_manager.index([], {})
    price_manager._loaded = False


async def _nodes_and_users(session):
    session.add_all([User(id=1, username="alice", token="a"), User(id=2, username="bob", token="b")])
    session.add_all([
        OllamaNode(id=1, name="openai", base_url="https://api.openai.com/v1", node_type="openai", is_active=True),
        OllamaNode(id=2, name="gpu", base_url="http://gpu-box:11434", node_type="ollama", is_active=True),
    ])
    await session.commit()


def _price(**fields):
    return admin_costs.PriceRequest(**{"provider_key": "openai", "model_key": "GPT-4o",
                                       "input_per_1m": 2.5, "output_per_1m": 10, **fields})


# --- prices ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_price_is_saved_listed_and_used_at_once(session):
    created = await admin_costs.save_price(_price(display_name="GPT-4o"), admin="root")
    listed = await admin_costs.list_prices(search="gpt", provider_key=None, source=None, limit=50, offset=0, admin="root")

    assert (created.provider_key, created.model_key, created.source) == ("openai", "gpt-4o", "manual")
    assert listed.total == 1 and listed.items[0].input_per_1m == 2.5
    assert price_manager.resolve(["gpt-4o"], OPENAI)[0].output_per_1m == Decimal("10")


@pytest.mark.asyncio
async def test_saving_the_same_model_again_replaces_its_price(session):
    first = await admin_costs.save_price(_price(cache_read_per_1m=1.25), admin="root")
    second = await admin_costs.save_price(_price(input_per_1m=3), admin="root")

    assert second.id == first.id
    assert (second.input_per_1m, second.cache_read_per_1m) == (3, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"model_key": "  "}, {"input_per_1m": -1}, {"billing_mode": "barter"},
], ids=["no-model", "negative", "unknown-billing"])
async def test_a_price_that_makes_no_sense_is_refused(session, fields):
    with pytest.raises(Exception) as exc:
        await admin_costs.save_price(_price(**fields), admin="root")

    assert getattr(exc.value, "status_code", 422) == 422


@pytest.mark.asyncio
async def test_search_takes_wildcards_literally(session):
    await admin_costs.save_price(_price(model_key="100%-model"), admin="root")
    await admin_costs.save_price(_price(model_key="other"), admin="root")

    async def found(text):
        page = await admin_costs.list_prices(
            search=text, provider_key=None, source=None, limit=50, offset=0, admin="root")
        return [item.model_key for item in page.items]

    assert await found("%") == ["100%-model"]
    assert await found("_") == []


@pytest.mark.asyncio
async def test_deleting_a_price_removes_its_bindings_too(session):
    await _nodes_and_users(session)
    price = await admin_costs.save_price(_price(), admin="root")
    await admin_costs.set_binding(
        admin_costs.BindingRequest(node_id=2, model_name="llama3", price_id=price.id), admin="root")

    await admin_costs.delete_price(price.id, admin="root")

    assert (await admin_costs.list_bindings(admin="root")) == []
    assert price_manager.resolve(["gpt-4o"], OPENAI) == (None, "unpriced")
    with pytest.raises(HTTPException) as exc:
        await admin_costs.delete_price(price.id, admin="root")
    assert exc.value.status_code == 404


# --- the public catalog ---------------------------------------------------------

CATALOG = {"openai": {"models": {
    "gpt-4o": {"name": "GPT-4o", "cost": {"input": 2.5, "output": 10}},
    "o-mini": {"name": "o-mini", "cost": {"input": 0.15, "output": 0.6}},
    "preview": {"name": "No price yet"},
}}}


@pytest.mark.asyncio
async def test_catalog_sync_adds_and_updates_but_never_touches_an_admins_price(session, monkeypatch):
    catalog = {"openai": {"models": dict(CATALOG["openai"]["models"])}}

    async def fetch(url, timeout):
        return catalog

    monkeypatch.setattr(admin_costs, "fetch_catalog", fetch)
    await admin_costs.save_price(_price(input_per_1m=99), admin="root")

    first = await admin_costs.sync_prices(admin="root")
    catalog["openai"]["models"]["o-mini"] = {"name": "o-mini", "cost": {"input": 0.2, "output": 0.6}}
    second = await admin_costs.sync_prices(admin="root")

    assert (first["created"], first["kept_manual"]) == (1, 1)
    assert (second["created"], second["updated"], second["kept_manual"]) == (0, 1, 1)
    assert price_manager.resolve(["gpt-4o"], OPENAI)[0].input_per_1m == Decimal("99")
    assert price_manager.resolve(["o-mini"], OPENAI)[0].input_per_1m == Decimal("0.2")


@pytest.mark.asyncio
async def test_a_catalog_that_cannot_be_fetched_is_a_502_and_changes_nothing(session, monkeypatch):
    async def fetch(url, timeout):
        raise RuntimeError("no route to host")

    monkeypatch.setattr(admin_costs, "fetch_catalog", fetch)

    with pytest.raises(HTTPException) as exc:
        await admin_costs.sync_prices(admin="root")

    assert exc.value.status_code == 502
    assert (await session.execute(select(ModelPrice))).scalars().all() == []


# --- bindings -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_binding_ties_a_model_on_a_node_to_a_price_and_can_be_removed(session):
    await _nodes_and_users(session)
    price = await admin_costs.save_price(_price(provider_key="", model_key="gpu-rate"), admin="root")
    gpu = {"node_id": 2, "node_type": "ollama", "service_key": None, "base_url": "http://gpu-box:11434"}

    bound = await admin_costs.set_binding(
        admin_costs.BindingRequest(node_id=2, model_name="Llama3", price_id=price.id), admin="root")
    assert (bound["node_name"], bound["model_name"], bound["price_id"]) == ("gpu", "llama3", price.id)
    assert price_manager.resolve(["llama3"], gpu)[1] == "bound"

    await admin_costs.set_binding(
        admin_costs.BindingRequest(node_id=2, model_name="llama3", price_id=None), admin="root")
    assert price_manager.resolve(["llama3"], gpu) == (None, "local")


@pytest.mark.asyncio
@pytest.mark.parametrize("node_id, price_id", [(99, None), (2, 999)], ids=["no-node", "no-price"])
async def test_a_binding_needs_a_real_node_and_price(session, node_id, price_id):
    await _nodes_and_users(session)

    with pytest.raises(HTTPException) as exc:
        await admin_costs.set_binding(
            admin_costs.BindingRequest(node_id=node_id, model_name="m", price_id=price_id or 1), admin="root")

    assert exc.value.status_code == 404


# --- reports --------------------------------------------------------------------

def _row(model="gpt-4o", user_id=1, node_id=1, cost="0.01", tokens=1000, group=None, days_ago=0, **extra):
    extra.setdefault("billing_mode", "usage" if cost is not None else None)
    return UserActivityLog(
        user_id=user_id, model_name=model, request_type="chat/completions", status_code=200,
        prompt_tokens=tokens * 3 // 4, completion_tokens=tokens // 4, total_tokens=tokens,
        node_id=node_id, model_group=group, cost_usd=Decimal(cost) if cost is not None else None,
        created_at=NOW - timedelta(days=days_ago, minutes=5), **extra,
    )


async def _traffic(session):
    await _nodes_and_users(session)
    session.add_all([
        _row(cost="0.50", group="fast", cached_tokens=100),
        _row(cost="0.25", user_id=2, days_ago=1),
        _row("llama3", node_id=2, cost="0", tokens=4000, billing_mode="local"),
        _row("mystery", cost=None, tokens=2000, user_id=2, group="fast"),
        _row("mystery", cost=None, tokens=0),              # failed before any token: not "unpriced"
        _row(cost="9.99", days_ago=40),                     # outside the default window
    ])
    await session.commit()


async def _report(name, **filters):
    window = admin_costs.CostFilter(**{"days": 30, **filters})
    return await getattr(admin_costs, name)(window=window, admin="root")


@pytest.mark.asyncio
async def test_summary_adds_up_the_window(session):
    await _traffic(session)

    summary = await _report("cost_summary")

    assert summary["requests"] == 5 and summary["total_tokens"] == 8000
    assert summary["cost_usd"] == pytest.approx(0.75)
    assert (summary["cached_tokens"], summary["unpriced_requests"]) == (100, 1)
    assert summary["by_billing_mode"]["local"]["requests"] == 1


@pytest.mark.asyncio
async def test_reports_break_the_cost_down(session):
    await _traffic(session)

    by_model = await _report("cost_by_model")
    by_group = await _report("cost_by_group")
    by_node = await _report("cost_by_node")
    by_user = await _report("cost_by_user")

    assert [(r["model"], r["requests"]) for r in by_model] == [("gpt-4o", 2), ("llama3", 1), ("mystery", 2)]
    assert by_model[0]["cost_usd"] == pytest.approx(0.75)
    assert [(r["group"], r["requests"]) for r in by_group] == [("fast", 2), (None, 3)]
    assert [(r["node_id"], r["node_name"], r["requests"]) for r in by_node] == [(1, "openai", 4), (2, "gpu", 1)]
    assert [(r["username"], round(r["cost_usd"], 2)) for r in by_user] == [("alice", 0.5), ("bob", 0.25)]


@pytest.mark.asyncio
async def test_filters_narrow_every_report(session):
    await _traffic(session)

    assert (await _report("cost_summary", user="bob"))["requests"] == 2
    assert (await _report("cost_summary", model="llama3"))["requests"] == 1
    assert (await _report("cost_summary", group="fast"))["cost_usd"] == pytest.approx(0.5)
    assert (await _report("cost_summary", node_id=2))["total_tokens"] == 4000
    assert (await _report("cost_summary", days=365))["cost_usd"] == pytest.approx(10.74)
    assert (await _report("cost_summary", user="nobody"))["requests"] == 0


@pytest.mark.asyncio
async def test_daily_report_has_a_row_for_every_day_of_the_window(session):
    await _traffic(session)

    days = await _report("cost_daily", days=3)

    assert len(days) in (3, 4) and [d["date"] for d in days] == sorted(d["date"] for d in days)
    assert sum(d["cost_usd"] for d in days) == pytest.approx(0.75)
    assert any(d["requests"] == 0 for d in days)


@pytest.mark.asyncio
async def test_models_that_ran_without_a_price_are_listed(session):
    await _traffic(session)

    unpriced = await _report("cost_unpriced")

    assert unpriced == [{"model": "mystery", "node_id": 1, "node_name": "openai",
                         "requests": 1, "total_tokens": 2000}]


@pytest.mark.asyncio
async def test_an_explicit_date_range_replaces_the_day_count(session):
    await _traffic(session)
    day = (NOW - timedelta(days=40, minutes=5)).date().isoformat()

    summary = await _report("cost_summary", start=day, end=day)

    assert summary["cost_usd"] == pytest.approx(9.99)
    with pytest.raises(HTTPException) as exc:
        await _report("cost_summary", start="2026-13-45")
    assert exc.value.status_code == 422


# --- pricing what already happened ----------------------------------------------

@pytest.mark.asyncio
async def test_old_rows_are_priced_once_their_model_has_a_price(session):
    await _traffic(session)
    await admin_costs.save_price(_price(model_key="mystery", input_per_1m=1, output_per_1m=1), admin="root")

    result = await admin_costs.reprice(admin_costs.RepriceRequest(days=30), admin="root")

    assert (result["examined"], result["updated"], result["remaining"]) == (2, 2, 0)
    assert (await _report("cost_unpriced")) == []
    assert (await _report("cost_summary"))["cost_usd"] == pytest.approx(0.75 + 0.002)


@pytest.mark.asyncio
async def test_repricing_works_in_bounded_steps_and_leaves_priced_rows_alone(session):
    await _traffic(session)
    await admin_costs.save_price(_price(model_key="mystery", input_per_1m=1, output_per_1m=1), admin="root")
    await admin_costs.save_price(_price(input_per_1m=1000, output_per_1m=1000), admin="root")  # gpt-4o, now dearer

    step = await admin_costs.reprice(admin_costs.RepriceRequest(days=30, limit=1), admin="root")

    assert (step["updated"], step["remaining"]) == (1, 1)
    assert (await _report("cost_by_model"))[0]["cost_usd"] == pytest.approx(0.75)  # history is not rewritten


# --- the response cache in the reports --------------------------------------------

@pytest.mark.asyncio
async def test_cache_report_counts_hits_and_what_they_saved(session):
    await _traffic(session)
    session.add_all([
        _row(cost="0", tokens=0, cache_status="hit", cost_saved_usd=Decimal("0.40"), node_id=None, group="fast"),
        _row(cost="0", tokens=0, cache_status="hit", cost_saved_usd=None, node_id=None, group="fast"),
    ])
    await session.commit()

    report = await _report("cost_cache")
    one_group = await _report("cost_cache", group="fast")

    assert (report["requests"], report["hits"]) == (7, 2)
    assert report["hit_rate"] == pytest.approx(2 / 7) and report["cost_saved_usd"] == pytest.approx(0.40)
    assert (one_group["requests"], one_group["hits"]) == (4, 2)
    assert (await _report("cost_cache", user="nobody")) == {
        "requests": 0, "hits": 0, "hit_rate": 0.0, "cost_saved_usd": 0.0}

