"""Web search through a pool of providers: adapters, order, quotas, cooldowns, and the admin API."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import admin_search
from app.crypto import decrypt_secret, encrypt_secret
from app.models_db import AuditLog, SearchProvider
from app.search_providers import (
    ProviderConfig,
    SearchProviderError,
    SearchResult,
    error_kind_for_status,
    search_brave,
    search_ollama,
    search_searxng,
)
from app.services import search_service
from app.services.search_service import is_capped, rank_providers
from tests._sqlite_session import open_sqlite_session, session_maker_for

TODAY, MONTH = "2026-11-28", "2026-11"


def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _config(kind, base_url="", api_key="key"):
    return ProviderConfig(id=1, name=f"my-{kind}", kind=kind, base_url=base_url, api_key=api_key)


# --- adapters ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ollama_adapter_posts_the_query_with_a_bearer_key():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=request.content)
        return httpx.Response(200, json={"results": [
            {"title": "T", "url": "https://a", "content": "C"}, {"title": "no url"}, "junk"]})

    results = await search_ollama(_config("ollama"), "what is new", 5, _client(handler))

    assert results == [SearchResult("T", "https://a", "C")]
    assert seen["url"] == "https://ollama.com/api/web_search" and seen["auth"] == "Bearer key"
    assert json.loads(seen["body"]) == {"query": "what is new", "max_results": 5}


@pytest.mark.asyncio
async def test_searxng_adapter_asks_for_json_and_accepts_the_root_or_the_search_address():
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, json={"results": [{"title": "T", "url": "https://a", "content": "C"}] * 9})

    root = await search_searxng(_config("searxng", "https://searx.example/", api_key=None), "q", 3, _client(handler))
    await search_searxng(_config("searxng", "https://searx.example/search"), "q", 3, _client(handler))

    assert len(root) == 3
    assert urls[0] == "https://searx.example/search?q=q&format=json" and urls[1] == urls[0]


@pytest.mark.asyncio
async def test_brave_adapter_sends_the_subscription_token():
    def handler(request):
        assert request.headers["x-subscription-token"] == "key" and request.url.params["count"] == "2"
        return httpx.Response(200, json={"web": {"results": [{"title": "T", "url": "https://a", "description": "D"}]}})

    assert await search_brave(_config("brave"), "q", 2, _client(handler)) == [SearchResult("T", "https://a", "D")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status, kind", [(429, "rate_limit"), (401, "config"), (403, "config"), (500, "transient")])
async def test_a_providers_error_says_how_to_treat_it(status, kind):
    with pytest.raises(SearchProviderError) as exc:
        await search_ollama(_config("ollama"), "q", 5, _client(lambda request: httpx.Response(status, text="no")))

    assert exc.value.kind == kind == error_kind_for_status(status)


@pytest.mark.asyncio
async def test_missing_key_broken_connection_and_a_non_json_answer():
    def refuse(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(SearchProviderError) as no_key:
        await search_ollama(_config("ollama", api_key=None), "q", 5, _client(refuse))
    with pytest.raises(SearchProviderError) as down:
        await search_ollama(_config("ollama"), "q", 5, _client(refuse))
    with pytest.raises(SearchProviderError) as html:
        await search_searxng(_config("searxng", "https://s"), "q", 5,
                             _client(lambda request: httpx.Response(200, text="<html>")))

    assert (no_key.value.kind, down.value.kind, html.value.kind) == ("config", "transient", "transient")


# --- order and quotas ---------------------------------------------------------------

def _p(pid, priority=0, **fields):
    base = dict(id=pid, priority=priority, is_active=True, daily_cap=None, monthly_cap=None,
                usage_day=None, usage_day_count=0, usage_month=None, usage_month_count=0)
    return SimpleNamespace(**{**base, **fields})


def test_higher_priority_first_and_equals_take_turns():
    pool = [_p(1), _p(2, priority=5), _p(3), _p(4)]

    assert [p.id for p in rank_providers(pool, TODAY, MONTH, set(), turn=0)] == [2, 1, 3, 4]
    assert [p.id for p in rank_providers(pool, TODAY, MONTH, set(), turn=1)] == [2, 3, 4, 1]
    assert [p.id for p in rank_providers(pool, TODAY, MONTH, set(), turn=5)] == [2, 4, 1, 3]


def test_inactive_cooling_and_spent_providers_are_left_out():
    pool = [_p(1, is_active=False), _p(2), _p(3, daily_cap=10, usage_day=TODAY, usage_day_count=10),
            _p(4, monthly_cap=5, usage_month=MONTH, usage_month_count=7), _p(5)]

    assert [p.id for p in rank_providers(pool, TODAY, MONTH, cooled_ids={5})] == [2]


def test_a_quota_counts_only_for_its_own_day_and_month():
    assert is_capped(_p(1, daily_cap=10, usage_day=TODAY, usage_day_count=10), TODAY, MONTH)
    assert not is_capped(_p(1, daily_cap=10, usage_day="2026-11-27", usage_day_count=10), TODAY, MONTH)
    assert not is_capped(_p(1, monthly_cap=5, usage_month="2026-10", usage_month_count=99), TODAY, MONTH)
    assert not is_capped(_p(1, usage_day=TODAY, usage_day_count=10**6), TODAY, MONTH)


# --- the pool -----------------------------------------------------------------------

class _Redis:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def mget(self, keys):
        return [self.store.get(key) for key in keys]


@pytest.fixture
def pool(monkeypatch):
    import app.database as database
    import app.redis as redis_module

    adapter = open_sqlite_session([SearchProvider.__table__, AuditLog.__table__])
    maker = session_maker_for(adapter)
    redis = _Redis()
    monkeypatch.setattr(database, "async_session_maker", maker)
    monkeypatch.setattr(admin_search, "async_session_maker", maker)
    monkeypatch.setattr(redis_module, "redis_manager", SimpleNamespace(redis_client=redis, _connected=True))
    search_service._rotation.clear()
    search_service._local_cooldowns.clear()
    return SimpleNamespace(session=adapter, redis=redis)


async def _add(pool, name, kind="ollama", **fields):
    row = SearchProvider(name=name, kind=kind, base_url=fields.pop("base_url", None), is_active=True,
                         api_key_encrypted=encrypt_secret({"api_key": "k-" + name}), **fields)
    pool.session.add(row)
    await pool.session.commit()
    return row.id


def _upstream(answers):
    """answers: bearer key -> status or list of results; records which keys were asked."""
    asked = []

    def handler(request):
        key = request.headers.get("authorization", "").replace("Bearer ", "")
        asked.append(key)
        answer = answers.get(key, 500)
        if isinstance(answer, int):
            return httpx.Response(answer, text="no")
        return httpx.Response(200, json={"results": answer})

    return _client(handler), asked


HIT = [{"title": "T", "url": "https://a", "content": "C"}]


async def _row(pool, provider_id):
    pool.session._session.expire_all() if hasattr(pool.session, "_session") else None
    return (await pool.session.execute(select(SearchProvider).where(SearchProvider.id == provider_id))).scalar_one()


@pytest.mark.asyncio
async def test_the_first_provider_answers_and_its_use_is_counted(pool):
    first = await _add(pool, "one", priority=5)
    await _add(pool, "two")
    client, asked = _upstream({"k-one": HIT, "k-two": HIT})

    outcome = await search_service.search("python news", 5, client=client)

    row = await _row(pool, first)
    assert (outcome.provider, outcome.cached, outcome.error) == ("one", False, None)
    assert outcome.results == [SearchResult("T", "https://a", "C")] and asked == ["k-one"]
    assert (row.usage_day_count, row.usage_month_count, row.health_status) == (1, 1, "healthy")
    assert row.last_used_at is not None


@pytest.mark.asyncio
async def test_a_failing_provider_is_skipped_cooled_and_not_charged(pool):
    first = await _add(pool, "one", priority=5)
    await _add(pool, "two")
    client, asked = _upstream({"k-one": 429, "k-two": HIT})

    outcome = await search_service.search("q", 5, client=client)
    again = await search_service.search("another question", 5, client=client)

    row = await _row(pool, first)
    assert outcome.provider == "two" and outcome.tried == [
        {"provider": "one", "error": "one: HTTP 429", "kind": "rate_limit"}]
    assert (row.usage_day_count, row.health_status, row.last_error) == (0, "unhealthy", "one: HTTP 429")
    assert again.provider == "two" and asked == ["k-one", "k-two", "k-two"]  # one is cooling: not asked again


@pytest.mark.asyncio
async def test_a_repeated_search_comes_from_the_cache(pool):
    provider = await _add(pool, "one")
    client, asked = _upstream({"k-one": HIT})

    first = await search_service.search("Python   News", 5, client=client)
    second = await search_service.search("python news", 5, client=client)
    fresh = await search_service.search("python news", 5, client=client, use_cache=False)

    assert (first.cached, second.cached, fresh.cached) == (False, True, False)
    assert second.results == first.results and second.provider == "one" and len(asked) == 2
    assert (await _row(pool, provider)).usage_day_count == 2


@pytest.mark.asyncio
async def test_a_provider_at_its_quota_is_not_asked(pool):
    capped = await _add(pool, "one", priority=5, daily_cap=1)
    await _add(pool, "two")
    client, asked = _upstream({"k-one": HIT, "k-two": HIT})

    answers = [(await search_service.search(f"q{n}", 5, client=client)).provider for n in range(3)]

    assert answers == ["one", "two", "two"] and asked == ["k-one", "k-two", "k-two"]
    assert (await _row(pool, capped)).usage_day_count == 1


@pytest.mark.asyncio
async def test_the_last_unit_of_a_quota_cannot_be_taken_twice(pool):
    from app.repositories.search_provider_repository import SearchProviderRepository

    provider = await _add(pool, "one", daily_cap=2, monthly_cap=10)
    repo = SearchProviderRepository(pool.session)

    taken = [await repo.reserve_use(provider, TODAY, MONTH) for _ in range(4)]
    await repo.refund_use(provider, TODAY, MONTH)
    after_refund = await repo.reserve_use(provider, TODAY, MONTH)
    next_day = await repo.reserve_use(provider, "2026-11-29", MONTH)
    await pool.session.commit()

    row = await _row(pool, provider)
    assert taken == [True, True, False, False] and after_refund and next_day
    assert (row.usage_day, row.usage_day_count, row.usage_month_count) == ("2026-11-29", 1, 3)


@pytest.mark.asyncio
async def test_when_nobody_can_answer_the_outcome_says_why(pool):
    empty = await search_service.search("q", 5)
    await _add(pool, "one")
    client, _ = _upstream({"k-one": 500})
    failed = await search_service.search("q", 5, client=client)
    cooling = await search_service.search("q", 5, client=client)
    blank = await search_service.search("   ", 5, client=client)

    assert empty.error == "no search provider is configured"
    assert failed.error == "no search provider could answer" and failed.results == []
    assert cooling.error == "every search provider is over its quota or cooling down"
    assert blank.error == "empty query"


@pytest.mark.asyncio
async def test_a_key_that_cannot_be_read_is_a_configuration_problem_not_a_crash(pool):
    await _add(pool, "one", priority=5)
    await _add(pool, "two")
    row = (await pool.session.execute(select(SearchProvider).where(SearchProvider.name == "one"))).scalar_one()
    row.api_key_encrypted = "not-a-token"
    await pool.session.commit()
    client, _ = _upstream({"k-two": HIT})

    outcome = await search_service.search("q", 5, client=client)

    assert outcome.provider == "two" and outcome.tried[0]["kind"] == "config"


# --- admin API ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_providers_key_is_stored_encrypted_and_never_returned(pool):
    created = await admin_search.create_provider(
        admin_search.ProviderCreate(name=" Ollama ", kind="ollama", api_key="secret-key", daily_cap=100), admin="root")
    listed = await admin_search.list_providers(admin="root")

    stored = (await pool.session.execute(select(SearchProvider))).scalar_one()
    assert (created["name"], created["has_key"], created["daily_cap"]) == ("Ollama", True, 100)
    assert created["default_base_url"] == "https://ollama.com/api/web_search"
    assert "secret-key" not in str(listed) and "api_key" not in created
    assert "secret-key" not in stored.api_key_encrypted
    assert decrypt_secret(stored.api_key_encrypted) == {"api_key": "secret-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("payload, status", [
    ({"name": "x", "kind": "bing"}, 422),
    ({"name": "x", "kind": "searxng"}, 422),
    ({"name": "x", "kind": "ollama", "base_url": "ftp://x"}, 422),
    ({"name": "taken", "kind": "ollama"}, 409),
], ids=["unknown-kind", "searxng-without-address", "odd-address", "duplicate"])
async def test_a_provider_that_cannot_work_is_refused(pool, payload, status):
    await admin_search.create_provider(admin_search.ProviderCreate(name="taken", kind="ollama"), admin="root")

    with pytest.raises(HTTPException) as exc:
        await admin_search.create_provider(admin_search.ProviderCreate(**payload), admin="root")

    assert exc.value.status_code == status


@pytest.mark.asyncio
async def test_updating_keeps_the_key_unless_one_is_sent(pool):
    created = await admin_search.create_provider(
        admin_search.ProviderCreate(name="one", kind="ollama", api_key="first", daily_cap=5), admin="root")
    pid = created["id"]

    renamed = await admin_search.update_provider(pid, admin_search.ProviderUpdate(name="uno", priority=3), admin="root")
    kept = decrypt_secret((await _row(pool, pid)).api_key_encrypted)
    await admin_search.update_provider(pid, admin_search.ProviderUpdate(api_key="second"), admin="root")
    replaced = decrypt_secret((await _row(pool, pid)).api_key_encrypted)
    cleared = await admin_search.update_provider(
        pid, admin_search.ProviderUpdate(api_key="", daily_cap=None, is_active=False), admin="root")

    assert (renamed["name"], renamed["priority"], renamed["daily_cap"], renamed["has_key"]) == ("uno", 3, 5, True)
    assert (kept, replaced) == ({"api_key": "first"}, {"api_key": "second"})
    assert (cleared["has_key"], cleared["daily_cap"], cleared["is_active"]) == (False, None, False)
    with pytest.raises(HTTPException) as exc:
        await admin_search.update_provider(999, admin_search.ProviderUpdate(priority=1), admin="root")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_reorder_and_delete(pool):
    ids = [(await admin_search.create_provider(
        admin_search.ProviderCreate(name=name, kind="ollama"), admin="root"))["id"] for name in ("a", "b", "c")]

    reordered = await admin_search.reorder_providers(admin_search.ReorderRequest(ids=[ids[2], ids[0], ids[1]]), admin="root")
    with pytest.raises(HTTPException) as incomplete:
        await admin_search.reorder_providers(admin_search.ReorderRequest(ids=ids[:2]), admin="root")
    await admin_search.delete_provider(ids[0], admin="root")
    with pytest.raises(HTTPException) as gone:
        await admin_search.delete_provider(ids[0], admin="root")

    assert [p["name"] for p in reordered["providers"]] == ["c", "a", "b"]
    assert (incomplete.value.status_code, gone.value.status_code) == (422, 404)
    assert [p["name"] for p in (await admin_search.list_providers(admin="root"))["providers"]] == ["c", "b"]


# --- the search endpoint ------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_search_endpoint_uses_the_pool_once_it_has_a_provider(pool, monkeypatch):
    from app import main
    from app.services import config_manager

    async def loaded():
        return None

    async def from_pool(query, count=10, **kw):
        return search_service.SearchOutcome(results=[SearchResult("T", "https://a", "S")], provider="one")

    monkeypatch.setattr(config_manager, "ensure_loaded", loaded)
    monkeypatch.setattr(config_manager, "_config_cache", {"search.web_search_api_key": ""})

    legacy = await main.brave_search_mock(request=None, q="python", count=3, username="alice")
    await _add(pool, "one")
    monkeypatch.setattr(search_service, "search", from_pool)
    pooled = await main.brave_search_mock(request=None, q="python", count=3, username="alice")

    assert "No API Key set" in legacy["web"]["results"][0]["title"]
    assert pooled["web"]["results"] == [{"title": "T", "url": "https://a", "description": "S"}]
    assert pooled["query"] == {"original": "python"}


@pytest.mark.asyncio
async def test_the_search_endpoint_says_so_when_the_pool_cannot_answer(pool, monkeypatch):
    from app import main
    from app.services import config_manager

    async def loaded():
        return None

    async def nothing(query, count=10, **kw):
        return search_service.SearchOutcome(error="no search provider could answer")

    monkeypatch.setattr(config_manager, "ensure_loaded", loaded)
    monkeypatch.setattr(search_service, "search", nothing)
    await _add(pool, "one")

    with pytest.raises(HTTPException) as exc:
        await main.brave_search_mock(request=None, q="python", count=3, username="alice")

    assert exc.value.status_code == 503 and "could answer" in exc.value.detail

