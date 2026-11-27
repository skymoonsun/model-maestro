"""Usage statistics count model traffic only, and count failures as failures.

Bug 1: "success" on the dashboard was ``status_code >= 200`` — every 4xx/5xx
was counted as a success as well as an error.

Bug 2: historical rows written for non-model requests (admin/API errors
logged with model ``unknown``) showed up as a model in "most used models",
in the models chart, in a user's per-model usage and in per-user request
totals.

The statements run for real against an in-memory SQLite database.
"""

from datetime import datetime

import pytest

from app.models_db import User, UserActivityLog
from app.repositories.user_activity_repository import UserActivityRepository
from app.services import dashboard_service as ds
from tests._sqlite_session import open_sqlite_session, session_maker_for


def _log(user_id, model, status, tokens=10):
    return UserActivityLog(
        user_id=user_id,
        model_name=model,
        prompt_tokens=tokens // 2,
        completion_tokens=tokens - tokens // 2,
        total_tokens=tokens,
        request_type="chat",
        status_code=status,
        duration_ms=100,
        created_at=datetime.utcnow(),
    )


@pytest.fixture
def session():
    adapter = open_sqlite_session(
        [User.__table__, UserActivityLog.__table__],
        # model_mappings has an ARRAY column; the stats only count its rows.
        ddl=["CREATE TABLE model_mappings (id INTEGER PRIMARY KEY)"],
    )
    adapter.add(User(id=1, username="ayse", token="t", is_active=True))
    adapter.add_all([
        _log(1, "gpt-oss:120b", 200),
        _log(1, "gpt-oss:120b", 200),
        _log(1, "gpt-oss:120b", 429),
        _log(1, "kimi-k2", 500),
        # Non-model rows: an admin API 404 and a docs 401 logged the old way.
        _log(1, "unknown", 404, tokens=0),
        _log(1, "unknown", 401, tokens=0),
    ])
    adapter._session.commit()
    return adapter


@pytest.mark.asyncio
async def test_today_success_excludes_failed_requests(session):
    stats = await ds.DashboardService()._get_requests_stats(session)

    assert stats["today"] == 6
    assert stats["today_success"] == 2
    assert stats["today_errors"] == 4


@pytest.mark.asyncio
async def test_most_used_models_skips_non_model_rows(session):
    stats = await ds.DashboardService()._get_models_stats(session)

    assert [m["name"] for m in stats["most_used"]] == ["gpt-oss:120b", "kimi-k2"]


@pytest.mark.asyncio
async def test_models_chart_skips_non_model_rows(session, monkeypatch):
    monkeypatch.setattr(ds, "async_session_maker", session_maker_for(session))

    chart = await ds.DashboardService().get_models_chart("7d")

    assert "unknown" not in chart["labels"]
    assert sorted(chart["labels"]) == ["gpt-oss:120b", "kimi-k2"]


@pytest.mark.asyncio
async def test_user_model_usage_skips_non_model_rows(session):
    usage = await UserActivityRepository(session).get_user_model_usage(user_id=1)

    assert sorted(row["model_name"] for row in usage) == ["gpt-oss:120b", "kimi-k2"]


@pytest.mark.asyncio
async def test_per_user_request_totals_skip_non_model_rows(session):
    stats = await UserActivityRepository(session).get_all_user_stats()

    assert stats == [{
        "username": "ayse",
        "total_requests": 4,
        "total_prompt_tokens": 20,
        "total_completion_tokens": 20,
        "total_tokens": 40,
    }]
