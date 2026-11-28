"""The request log shows the group a request was addressed to, the node that served it and its cost."""

from datetime import datetime
from decimal import Decimal

import pytest

from app.models_db import Credential, OllamaNode, User, UserActivityLog
from app.services import dashboard_service as ds
from tests._sqlite_session import open_sqlite_session, session_maker_for


@pytest.fixture
def session(monkeypatch):
    adapter = open_sqlite_session([Credential.__table__, OllamaNode.__table__, User.__table__,
                                   UserActivityLog.__table__])
    monkeypatch.setattr(ds, "async_session_maker", session_maker_for(adapter))
    return adapter


async def _logs(session):
    session.add(User(id=1, username="alice", token="t"))
    session.add(OllamaNode(id=7, name="openai-eu", base_url="https://api.openai.com/v1",
                           node_type="openai", is_active=True))
    common = dict(user_id=1, request_type="chat/completions", status_code=200, created_at=datetime.utcnow())
    session.add_all([
        UserActivityLog(model_name="big", model_group="fast", node_id=7, prompt_tokens=100, completion_tokens=20,
                        total_tokens=120, cached_tokens=64, cost_usd=Decimal("0.00123"), billing_mode="usage",
                        **common),
        UserActivityLog(model_name="fast-embed", total_tokens=5, **common),
        UserActivityLog(model_name="other", total_tokens=5, **common),
    ])
    await session.commit()


@pytest.mark.asyncio
async def test_a_log_entry_carries_group_node_and_cost(session):
    await _logs(session)

    result = await ds.dashboard_service.get_requests_log(model_name="big")

    (entry,) = result["logs"]
    assert (entry["model_name"], entry["model_group"]) == ("big", "fast")
    assert (entry["node_id"], entry["node_name"]) == (7, "openai-eu")
    assert (entry["cached_tokens"], entry["billing_mode"]) == (64, "usage")
    assert entry["cost_usd"] == pytest.approx(0.00123)


@pytest.mark.asyncio
async def test_an_entry_without_them_says_so(session):
    await _logs(session)

    (entry,) = (await ds.dashboard_service.get_requests_log(model_name="other"))["logs"]

    assert (entry["model_group"], entry["node_id"], entry["node_name"], entry["cost_usd"]) == (None, None, None, None)


@pytest.mark.asyncio
async def test_the_model_filter_also_finds_requests_by_their_group(session):
    await _logs(session)

    result = await ds.dashboard_service.get_requests_log(model_name="fast")

    assert sorted(entry["model_name"] for entry in result["logs"]) == ["big", "fast-embed"]
    assert result["total"] == 2
