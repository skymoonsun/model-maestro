"""System prompt repository — data access for admin-defined system prompts."""

from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import SystemPrompt

# Allowed scope types for validation (kept here as the single source of truth).
VALID_SCOPE_TYPES = ("user", "model", "mapping", "node", "group")


class SystemPromptRepository:
    """Repository for SystemPrompt CRUD operations."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_all(self) -> List[SystemPrompt]:
        """Return all prompts grouped for admin display: same (scope_type,
        scope_value) rows contiguous, ordered by priority desc within a group."""
        result = await self.session.execute(
            select(SystemPrompt).order_by(
                SystemPrompt.scope_type,
                SystemPrompt.scope_value,
                SystemPrompt.priority.desc(),
                SystemPrompt.id,
            )
        )
        return list(result.scalars().all())

    async def get_all_active(self) -> List[SystemPrompt]:
        """Return active prompts (used to build the injection cache)."""
        result = await self.session.execute(
            select(SystemPrompt).where(SystemPrompt.is_active.is_(True))
        )
        return list(result.scalars().all())

    async def get_by_id(self, prompt_id: int) -> Optional[SystemPrompt]:
        result = await self.session.execute(
            select(SystemPrompt).where(SystemPrompt.id == prompt_id)
        )
        return result.scalar_one_or_none()

    async def get_by_ids(self, prompt_ids: List[int]) -> List[SystemPrompt]:
        result = await self.session.execute(
            select(SystemPrompt).where(SystemPrompt.id.in_(prompt_ids))
        )
        return list(result.scalars().all())

    async def set_priorities(self, priorities: dict) -> None:
        """Bulk-assign priorities: {prompt_id: priority}. Caller commits."""
        rows = await self.get_by_ids(list(priorities.keys()))
        for row in rows:
            row.priority = priorities[row.id]
        await self.session.flush()

    async def create(
        self,
        scope_type: str,
        scope_value: str,
        prompt: str,
        priority: int = 0,
        is_active: bool = True,
        description: Optional[str] = None,
        conditions: Optional[Dict[str, Any]] = None,
    ) -> SystemPrompt:
        """Add a prompt. Flushes but does not commit: the caller records the
        first version snapshot in the same transaction and commits both."""
        row = SystemPrompt(
            scope_type=scope_type,
            scope_value=scope_value,
            prompt=prompt,
            priority=priority,
            is_active=is_active,
            description=description,
            conditions=conditions,
            version=1,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def update(self, row: SystemPrompt, **fields) -> SystemPrompt:
        """Apply provided (non-None) fields. Flushes but does not commit, so a
        version snapshot can join the same transaction."""
        for key, value in fields.items():
            if value is not None and hasattr(row, key):
                setattr(row, key, value)
        await self.session.flush()
        return row

    async def delete(self, row: SystemPrompt) -> None:
        await self.session.delete(row)
        await self.session.commit()
