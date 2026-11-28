"""Aggregations over the request log for the cost reports."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import OllamaNode, User, UserActivityLog

Log = UserActivityLog


@dataclass
class CostWindow:
    """Which rows a report is about. ``start`` inclusive, ``end`` exclusive."""

    start: datetime
    end: datetime
    user_id: Optional[int] = None
    node_id: Optional[int] = None  # 0 = rows that no node is known for
    model: Optional[str] = None
    group: Optional[str] = None


def _unpriced() -> Any:
    """A request that used tokens and has no cost: its model has no price."""
    return (Log.cost_usd.is_(None)) & (Log.total_tokens > 0)


def _measures() -> List[Any]:
    return [
        func.count(Log.id).label("requests"),
        func.coalesce(func.sum(Log.prompt_tokens), 0).label("prompt_tokens"),
        func.coalesce(func.sum(Log.completion_tokens), 0).label("completion_tokens"),
        func.coalesce(func.sum(Log.total_tokens), 0).label("total_tokens"),
        func.coalesce(func.sum(Log.cached_tokens), 0).label("cached_tokens"),
        func.coalesce(func.sum(Log.cost_usd), 0).label("cost_usd"),
        func.coalesce(func.sum(case((_unpriced(), 1), else_=0)), 0).label("unpriced_requests"),
    ]


def _numbers(row: Any) -> Dict[str, Any]:
    return {
        "requests": int(row.requests or 0),
        "prompt_tokens": int(row.prompt_tokens or 0),
        "completion_tokens": int(row.completion_tokens or 0),
        "total_tokens": int(row.total_tokens or 0),
        "cached_tokens": int(row.cached_tokens or 0),
        "cost_usd": float(row.cost_usd or 0),
        "unpriced_requests": int(row.unpriced_requests or 0),
    }


class CostReportRepository:
    """Read-only cost aggregations."""

    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def conditions(window: CostWindow) -> List[Any]:
        """The WHERE clauses of a window."""
        found = [Log.created_at >= window.start, Log.created_at < window.end]
        if window.user_id is not None:
            found.append(Log.user_id == window.user_id)
        if window.node_id is not None:
            found.append(Log.node_id.is_(None) if window.node_id == 0 else Log.node_id == window.node_id)
        if window.model:
            found.append(func.lower(Log.model_name) == window.model.strip().lower())
        if window.group:
            found.append(Log.model_group == window.group)
        return found

    async def totals(self, window: CostWindow) -> Dict[str, Any]:
        """One set of numbers for the whole window, with a split by billing mode."""
        where = self.conditions(window)
        total = (await self.session.execute(select(*_measures()).where(*where))).one()
        result = _numbers(total)
        modes = (await self.session.execute(
            select(Log.billing_mode, *_measures()).where(*where).group_by(Log.billing_mode)
        )).all()
        result["by_billing_mode"] = {
            (row.billing_mode or "unpriced"): {
                "requests": int(row.requests or 0), "total_tokens": int(row.total_tokens or 0),
                "cost_usd": float(row.cost_usd or 0),
            } for row in modes
        }
        return result

    async def grouped(self, window: CostWindow, by: str) -> List[Dict[str, Any]]:
        """The window broken down by ``model``, ``group``, ``node`` or ``user``; dearest first."""
        where = self.conditions(window)
        order = [func.coalesce(func.sum(Log.cost_usd), 0).desc(), func.coalesce(func.sum(Log.total_tokens), 0).desc()]
        if by == "model":
            rows = (await self.session.execute(
                select(Log.model_name, *_measures()).where(*where).group_by(Log.model_name).order_by(*order)
            )).all()
            return [{"model": row.model_name, **_numbers(row)} for row in rows]
        if by == "group":
            rows = (await self.session.execute(
                select(Log.model_group, *_measures()).where(*where).group_by(Log.model_group).order_by(*order)
            )).all()
            return [{"group": row.model_group, **_numbers(row)} for row in rows]
        if by == "node":
            rows = (await self.session.execute(
                select(Log.node_id, OllamaNode.name.label("node_name"), *_measures())
                .join(OllamaNode, OllamaNode.id == Log.node_id, isouter=True)
                .where(*where).group_by(Log.node_id, OllamaNode.name).order_by(*order)
            )).all()
            return [{"node_id": row.node_id, "node_name": row.node_name, **_numbers(row)} for row in rows]
        if by == "user":
            rows = (await self.session.execute(
                select(Log.user_id, User.username, *_measures())
                .join(User, User.id == Log.user_id, isouter=True)
                .where(*where).group_by(Log.user_id, User.username).order_by(*order)
            )).all()
            return [{"user_id": row.user_id, "username": row.username, **_numbers(row)} for row in rows]
        raise ValueError(f"unknown breakdown: {by}")

    async def daily(self, window: CostWindow) -> List[Dict[str, Any]]:
        """One row per UTC day of the window, days without traffic included."""
        day = func.date(Log.created_at)
        rows = (await self.session.execute(
            select(day.label("day"), *_measures()).where(*self.conditions(window)).group_by(day)
        )).all()
        by_day = {str(row.day)[:10]: _numbers(row) for row in rows}
        empty = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                 "cached_tokens": 0, "cost_usd": 0.0, "unpriced_requests": 0}
        result: List[Dict[str, Any]] = []
        current: date = window.start.date()
        last: date = (window.end - timedelta(microseconds=1)).date()
        while current <= last:
            key = current.isoformat()
            result.append({"date": key, **by_day.get(key, empty)})
            current += timedelta(days=1)
        return result

    async def unpriced(self, window: CostWindow, limit: int = 200) -> List[Dict[str, Any]]:
        """Models that used tokens without a price, per node; most tokens first."""
        rows = (await self.session.execute(
            select(
                Log.model_name, Log.node_id, OllamaNode.name.label("node_name"),
                func.count(Log.id).label("requests"),
                func.coalesce(func.sum(Log.total_tokens), 0).label("total_tokens"),
            )
            .join(OllamaNode, OllamaNode.id == Log.node_id, isouter=True)
            .where(*self.conditions(window), _unpriced())
            .group_by(Log.model_name, Log.node_id, OllamaNode.name)
            .order_by(func.sum(Log.total_tokens).desc()).limit(limit)
        )).all()
        return [
            {"model": row.model_name, "node_id": row.node_id, "node_name": row.node_name,
             "requests": int(row.requests or 0), "total_tokens": int(row.total_tokens or 0)}
            for row in rows
        ]

    async def cache(self, window: CostWindow) -> Dict[str, Any]:
        """How much of the window was answered from the response cache, and what that saved."""
        hit = Log.cache_status == "hit"
        row = (await self.session.execute(
            select(
                func.count(Log.id).label("requests"),
                func.coalesce(func.sum(case((hit, 1), else_=0)), 0).label("hits"),
                func.coalesce(func.sum(Log.cost_saved_usd), 0).label("cost_saved_usd"),
            ).where(*self.conditions(window))
        )).one()
        requests, hits = int(row.requests or 0), int(row.hits or 0)
        return {
            "requests": requests, "hits": hits,
            "hit_rate": (hits / requests) if requests else 0.0,
            "cost_saved_usd": float(row.cost_saved_usd or 0),
        }

    async def rows_without_cost(self, window: CostWindow, after_id: int, limit: int) -> List[UserActivityLog]:
        """Rows of the window that have no cost yet, oldest first, after a given row id."""
        return list((await self.session.execute(
            select(Log).where(*self.conditions(window), Log.cost_usd.is_(None), Log.id > after_id)
            .order_by(Log.id).limit(limit)
        )).scalars().all())

    async def count_without_cost(self, window: CostWindow, after_id: int) -> int:
        """How many such rows are left after a given row id."""
        return int((await self.session.execute(
            select(func.count(Log.id)).where(*self.conditions(window), Log.cost_usd.is_(None), Log.id > after_id)
        )).scalar() or 0)
