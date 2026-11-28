"""Stored routing traces of flow groups."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import RoutingTrace


class RoutingTraceRepository:
    """Data access for ``RoutingTrace``."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def insert(self, row: Dict[str, Any]) -> RoutingTrace:
        """Store one finished trace."""
        trace = RoutingTrace(**row)
        self.session.add(trace)
        await self.session.commit()
        await self.session.refresh(trace)
        return trace

    async def list_for_group(
        self, group_name: str, limit: int = 50, before_id: Optional[int] = None
    ) -> List[RoutingTrace]:
        """A group's traces, newest first. ``before_id`` continues after a previous page."""
        stmt = select(RoutingTrace).where(RoutingTrace.group_name == group_name)
        if before_id is not None:
            stmt = stmt.where(RoutingTrace.id < before_id)
        result = await self.session.execute(stmt.order_by(RoutingTrace.id.desc()).limit(limit))
        return list(result.scalars().all())

    async def delete_older_than(self, days: int) -> int:
        """Remove traces older than ``days``; returns how many."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        result = await self.session.execute(
            delete(RoutingTrace).where(RoutingTrace.created_at < cutoff)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return result.rowcount or 0
