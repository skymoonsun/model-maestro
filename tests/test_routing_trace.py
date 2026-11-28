"""What a flow did with a request is recorded, so an admin can see why it went where it went."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.responses import StreamingResponse

from app import flow_routing, routing_trace
from app.flow_schema import validate_flow_config
from app.models_db import RoutingTrace
from app.proxy import OllamaProxy
from app.repositories.routing_trace_repository import RoutingTraceRepository
from tests._sqlite_session import open_sqlite_session, session_maker_for

BIG, SMALL, SPARE = 1, 2, 3
NAMES = {BIG: "big", SMALL: "small", SPARE: "spare"}


class _Manager:
    def __init__(self, inactive=()):
        self._inactive = set(inactive)

    def member_by_id(self, group, member_id):
        if member_id in self._inactive:
            return None
        return SimpleNamespace(id=member_id, model_display_name=NAMES[member_id], cost_per_1m=None)

    def preferred_node_ids_for_member(self, member):
        return None


def _flow(*status_edges, default_target=None):
    return validate_flow_config({
        "nodes": [{"id": "in", "type": "entry"}, {"id": "r", "type": "router", "router": "rule"},
                  *({"id": NAMES[m], "type": "member", "member_id": m} for m in NAMES)],
        "edges": [
            {"id": "e0", "from": "in", "to": "r", "kind": "route"},
            {"id": "long", "from": "r", "to": "big", "kind": "route",
             "when": {"conditions": [{"field": "input_chars", "op": ">", "value": 20}]}},
            {"id": "otherwise", "from": "r", "to": "small", "kind": "route", "when": {"else": True}},
            *status_edges,
        ],
        "default_target": default_target,
    }, set(NAMES))


def _status(edge_id, source, target, action=None, **when):
    edge = {"id": edge_id, "from": source, "to": target, "kind": "status"}
    if when:
        edge["when"] = when
    if action:
        edge["action"] = action
    return edge


def _request(text="a" * 50):
    return {"model": "fast", "messages": [{"role": "user", "content": text}],
            "_auth": {"username": "alice"}}


@pytest.fixture
def stored(monkeypatch):
    """Rows a finished trace would have been written with."""
    rows = []

    async def persist(row):
        rows.append(row)

    monkeypatch.setattr(routing_trace, "_persist", persist)
    monkeypatch.setattr(flow_routing, "set_cooldown", AsyncMock())
    return rows


async def _settle():
    await asyncio.sleep(0)
    await asyncio.sleep(0)


# --- the collector ------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_flow_request_leaves_a_trace_of_its_path(stored):
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())

    routing_trace.finish(status_code=200, duration_ms=120)
    await _settle()

    (row,) = stored
    assert (row["group_name"], row["strategy"], row["username"]) == ("fast", "flow", "alice")
    assert (row["outcome"], row["status_code"], row["selected_model"], row["attempts"], row["duration_ms"]) == (
        "ok", 200, "big", 1, 120,
    )
    assert row["path"] == [{"type": "pick", "path": ["in", "r", "big"], "model": "big"}]
    assert row["context"]["input_chars"] == 50 and row["context"]["username"] == "alice"


@pytest.mark.asyncio
async def test_failover_decisions_are_part_of_the_trace(stored):
    flow = _flow(
        _status("again", "big", "big", action={"max_retries": 1, "retry_delay_sec": 0.5, "cooldown_sec": 30}),
        _status("s", "big", "spare", codes=["5xx"]),
    )
    request = _request()
    routing_trace.start()
    await flow_routing.pick_initial("fast", flow, request, _Manager())
    await flow_routing.next_step("fast", flow, request, 503, 7, _Manager())
    await flow_routing.next_step("fast", flow, request, 503, 7, _Manager())
    await flow_routing.next_step("fast", flow, request, 502, None, _Manager())

    routing_trace.finish(status_code=502, duration_ms=900)
    await _settle()

    (row,) = stored
    assert [step["type"] for step in row["path"]] == ["pick", "retry", "cooldown", "goto", "give_up"]
    assert row["path"][1] == {"type": "retry", "status": 503, "edge": "again", "model": "big",
                              "attempt": 1, "delay_sec": 0.5}
    assert row["path"][2] == {"type": "cooldown", "member_id": BIG, "node_id": 7, "seconds": 30}
    assert row["path"][3] == {"type": "goto", "status": 503, "edge": "s", "tier": "any",
                              "codes": ["5xx"], "path": ["spare"], "model": "spare"}
    assert row["path"][4] == {"type": "give_up", "status": 502}
    assert (row["outcome"], row["selected_model"], row["attempts"]) == ("error", "spare", 3)


@pytest.mark.asyncio
async def test_the_default_target_shows_up_as_such(stored):
    request = _request()
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(default_target="spare"), request, _Manager())
    await flow_routing.next_step("fast", _flow(default_target="spare"), request, 503, None, _Manager())

    routing_trace.finish(status_code=200, duration_ms=10)
    await _settle()

    assert stored[0]["path"][1] == {"type": "default", "status": 503, "path": ["spare"], "model": "spare"}


@pytest.mark.asyncio
async def test_a_flow_that_could_not_pick_is_recorded_as_degraded(stored):
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager(inactive={BIG, SMALL, SPARE}))

    routing_trace.finish(status_code=200, duration_ms=10)
    await _settle()

    (row,) = stored
    assert row["path"] == [{"type": "degrade", "reason": "no usable member can be reached"}]
    assert row["selected_model"] is None


@pytest.mark.asyncio
async def test_a_request_that_no_flow_touched_leaves_no_trace(stored):
    routing_trace.start()

    routing_trace.finish(status_code=200, duration_ms=10)
    await _settle()

    assert stored == []


@pytest.mark.asyncio
async def test_a_trace_is_written_once_however_often_the_request_ends(stored):
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())

    routing_trace.finish(status_code=502, duration_ms=10)
    routing_trace.finish(status_code=200, duration_ms=20)
    await _settle()

    assert [row["status_code"] for row in stored] == [502]


@pytest.mark.asyncio
async def test_nothing_is_recorded_outside_a_request(stored):
    routing_trace._current.set(None)

    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())
    routing_trace.finish(status_code=200, duration_ms=1)
    await _settle()

    assert stored == []


@pytest.mark.asyncio
async def test_a_trace_cannot_grow_without_bound(stored):
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())
    for number in range(500):
        routing_trace.add("retry", attempt=number)

    routing_trace.finish(status_code=200, duration_ms=1)
    await _settle()

    assert len(stored[0]["path"]) == routing_trace.MAX_STEPS


@pytest.mark.asyncio
async def test_a_failing_store_never_reaches_the_request(monkeypatch):
    async def broken(row):
        raise RuntimeError("database is down")

    monkeypatch.setattr(routing_trace, "_persist", broken)
    routing_trace.start()
    await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())

    routing_trace.finish(status_code=200, duration_ms=1)
    await _settle()


# --- where a request ends -----------------------------------------------------

def _proxy_with_inner(monkeypatch, inner):
    proxy = OllamaProxy()

    async def run(**kwargs):
        await flow_routing.pick_initial("fast", _flow(), _request(), _Manager())
        return await inner(proxy)

    monkeypatch.setattr(proxy, "_proxy_request_inner", run)
    return proxy


@pytest.mark.asyncio
async def test_a_successful_request_closes_its_trace(stored, monkeypatch):
    async def inner(proxy):
        return {"ok": True}

    await _proxy_with_inner(monkeypatch, inner).proxy_request(method="POST", endpoint="/api/chat", data={})
    await _settle()

    assert [(row["outcome"], row["status_code"]) for row in stored] == [("ok", 200)]


@pytest.mark.asyncio
async def test_a_failed_request_closes_its_trace_with_the_error_status(stored, monkeypatch):
    async def inner(proxy):
        raise HTTPException(status_code=503, detail="all nodes down")

    with pytest.raises(HTTPException):
        await _proxy_with_inner(monkeypatch, inner).proxy_request(method="POST", endpoint="/api/chat", data={})
    await _settle()

    assert [(row["outcome"], row["status_code"]) for row in stored] == [("error", 503)]


@pytest.mark.asyncio
async def test_a_streamed_request_closes_its_trace_when_the_stream_is_logged(stored, monkeypatch):
    async def inner(proxy):
        async def body():
            yield b"chunk"
            await proxy._log_user_activity(
                username="alice", model_name="big", request_type="chat", status_code=200, duration_ms=5)

        return StreamingResponse(body())

    proxy = _proxy_with_inner(monkeypatch, inner)
    monkeypatch.setattr("app.proxy.redis_manager", None, raising=False)

    response = await proxy.proxy_request(method="POST", endpoint="/api/chat", data={}, stream=True)
    await _settle()
    assert stored == []  # the stream has not run yet

    async for _ in response.body_iterator:
        pass
    await _settle()

    assert [(row["outcome"], row["status_code"]) for row in stored] == [("ok", 200)]


# --- storage ------------------------------------------------------------------

@pytest.fixture
def session():
    return open_sqlite_session([RoutingTrace.__table__])


def _row(group="fast", **fields):
    row = {"group_name": group, "strategy": "flow", "username": "alice", "status_code": 200,
           "outcome": "ok", "selected_model": "big", "attempts": 1, "duration_ms": 5,
           "context": {"input_chars": 3}, "path": [{"type": "pick"}]}
    row.update(fields)
    return row


@pytest.mark.asyncio
async def test_traces_are_listed_newest_first_and_paged_by_id(session):
    repo = RoutingTraceRepository(session)
    ids = [(await repo.insert(_row(selected_model=f"m{n}"))).id for n in range(5)]
    await repo.insert(_row(group="other"))

    first_page = await repo.list_for_group("fast", limit=2)
    second_page = await repo.list_for_group("fast", limit=2, before_id=first_page[-1].id)

    assert [t.id for t in first_page] == ids[:2:-1][:2] == [ids[4], ids[3]]
    assert [t.id for t in second_page] == [ids[2], ids[1]]
    assert first_page[0].path == [{"type": "pick"}] and first_page[0].context == {"input_chars": 3}


@pytest.mark.asyncio
async def test_old_traces_are_removed(session):
    repo = RoutingTraceRepository(session)
    old = await repo.insert(_row())
    old.created_at = datetime.now(timezone.utc) - timedelta(days=30)
    await session.commit()
    fresh = await repo.insert(_row())

    removed = await repo.delete_older_than(days=14)

    assert removed == 1
    assert [t.id for t in await repo.list_for_group("fast", limit=10)] == [fresh.id]


@pytest.mark.asyncio
async def test_a_finished_trace_is_stored_through_the_repository(session, monkeypatch):
    import app.database as database

    monkeypatch.setattr(database, "async_session_maker", session_maker_for(session))
    monkeypatch.setattr(routing_trace, "_PRUNE_EVERY", 1)

    await routing_trace._persist(_row())

    stored_rows = await RoutingTraceRepository(session).list_for_group("fast", limit=10)
    assert [(t.outcome, t.selected_model) for t in stored_rows] == [("ok", "big")]
