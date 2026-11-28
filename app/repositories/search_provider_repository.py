"""Data access for the web search provider pool."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import SearchProvider

P = SearchProvider


class SearchProviderRepository:
    """Repository for ``search_providers``."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_all(self) -> List[SearchProvider]:
        """Every provider, in the order they are asked."""
        return list((await self.session.execute(
            select(P).order_by(P.priority.desc(), P.id))).scalars().all())

    async def list_active(self) -> List[SearchProvider]:
        """The providers a search may use."""
        return [provider for provider in await self.list_all() if provider.is_active]

    async def get(self, provider_id: int) -> Optional[SearchProvider]:
        """A provider by id."""
        return (await self.session.execute(select(P).where(P.id == provider_id))).scalar_one_or_none()

    async def get_by_name(self, name: str) -> Optional[SearchProvider]:
        """A provider by its unique name."""
        return (await self.session.execute(select(P).where(P.name == name).limit(1))).scalar_one_or_none()

    async def create(self, **fields: Any) -> SearchProvider:
        """Add a provider."""
        row = SearchProvider(**fields)
        self.session.add(row)
        await self.session.flush()
        return row

    async def update(self, provider_id: int, fields: Dict[str, Any]) -> Optional[SearchProvider]:
        """Change the given fields of a provider (a None value is written as NULL)."""
        row = await self.get(provider_id)
        if row is None:
            return None
        for name, value in fields.items():
            setattr(row, name, value)
        await self.session.flush()
        return row

    async def delete(self, provider_id: int) -> bool:
        """Remove a provider. False when there is no such provider."""
        row = await self.get(provider_id)
        if row is None:
            return False
        await self.session.delete(row)
        await self.session.flush()
        return True

    async def reorder(self, ids: Sequence[int]) -> None:
        """Make the given providers be asked in this order (first = highest priority)."""
        top = len(ids)
        for position, provider_id in enumerate(ids):
            await self.session.execute(update(P).where(P.id == provider_id).values(priority=top - position))
        await self.session.flush()

    async def reserve_use(self, provider_id: int, today: str, month: str) -> bool:
        """Count one search against a provider's quotas — unless that would exceed one.

        One statement, so two searches at the same moment cannot both take
        the last unit of a quota. A counter that belongs to an earlier day or
        month starts over.
        """
        day_open = or_(P.daily_cap.is_(None), P.usage_day.is_(None), P.usage_day != today,
                       P.usage_day_count < P.daily_cap)
        month_open = or_(P.monthly_cap.is_(None), P.usage_month.is_(None), P.usage_month != month,
                         P.usage_month_count < P.monthly_cap)
        result = await self.session.execute(
            update(P)
            .where(and_(P.id == provider_id, P.is_active.is_(True), day_open, month_open))
            .values(
                usage_day_count=case((P.usage_day == today, P.usage_day_count + 1), else_=1),
                usage_day=today,
                usage_month_count=case((P.usage_month == month, P.usage_month_count + 1), else_=1),
                usage_month=month,
                last_used_at=datetime.now(timezone.utc),
            )
            .execution_options(synchronize_session=False)
        )
        return (result.rowcount or 0) == 1

    async def refund_use(self, provider_id: int, today: str, month: str) -> None:
        """Give back a reserved search that the provider did not serve."""
        await self.session.execute(
            update(P)
            .where(P.id == provider_id)
            .values(
                usage_day_count=case(
                    (and_(P.usage_day == today, P.usage_day_count > 0), P.usage_day_count - 1),
                    else_=P.usage_day_count),
                usage_month_count=case(
                    (and_(P.usage_month == month, P.usage_month_count > 0), P.usage_month_count - 1),
                    else_=P.usage_month_count),
            )
            .execution_options(synchronize_session=False)
        )

    async def mark_health(self, provider_id: int, status: str, error: Optional[str] = None) -> None:
        """Record how a provider's last real search went."""
        await self.session.execute(
            update(P).where(P.id == provider_id)
            .values(health_status=status, last_error=(error or None) and error[:1000])
            .execution_options(synchronize_session=False)
        )
