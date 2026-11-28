"""History of system prompts: one snapshot per change of content."""

from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import SystemPromptVersion

# Snapshots kept per prompt; older ones are pruned.
VERSION_RETENTION = 50

# Only these fields make a new version. ``is_active`` and ``priority`` are
# operational switches: the on/off toggle and drag-and-drop reordering would
# otherwise bury the history in noise.
CONTENT_FIELDS = ("prompt", "scope_type", "scope_value", "description", "conditions")


def content_changed(prompt_row: Any, updates: Dict[str, Any]) -> bool:
    """Does ``updates`` change any content field of the prompt?

    A ``None`` value means "not sent" and is ignored, as in a PATCH.
    """
    for field in CONTENT_FIELDS:
        new = updates.get(field)
        if new is None:
            continue
        if new != getattr(prompt_row, field, None):
            return True
    return False


class SystemPromptVersionRepository:
    """Data access for ``SystemPromptVersion``. Nothing here commits; the caller does."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def snapshot(
        self,
        prompt_row: Any,
        *,
        change_note: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> SystemPromptVersion:
        """Record the prompt's CURRENT state under its current version number."""
        row = SystemPromptVersion(
            prompt_id=prompt_row.id,
            version=prompt_row.version or 1,
            scope_type=prompt_row.scope_type,
            scope_value=prompt_row.scope_value,
            prompt=prompt_row.prompt,
            priority=prompt_row.priority or 0,
            description=prompt_row.description,
            is_active=prompt_row.is_active,
            conditions=prompt_row.conditions,
            change_note=change_note,
            created_by=created_by,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def list_for_prompt(self, prompt_id: int) -> List[SystemPromptVersion]:
        """A prompt's snapshots, newest first."""
        result = await self.session.execute(
            select(SystemPromptVersion)
            .where(SystemPromptVersion.prompt_id == prompt_id)
            .order_by(SystemPromptVersion.version.desc())
        )
        return list(result.scalars().all())

    async def get(self, prompt_id: int, version: int) -> Optional[SystemPromptVersion]:
        """One snapshot of a prompt, or None."""
        result = await self.session.execute(
            select(SystemPromptVersion).where(
                SystemPromptVersion.prompt_id == prompt_id,
                SystemPromptVersion.version == version,
            ).limit(1)
        )
        return result.scalar_one_or_none()

    async def prune(self, prompt_id: int, keep: Optional[int] = None) -> int:
        """Keep the newest ``keep`` snapshots (default ``VERSION_RETENTION``); returns how many were removed."""
        keep = VERSION_RETENTION if keep is None else keep
        result = await self.session.execute(
            select(SystemPromptVersion.version)
            .where(SystemPromptVersion.prompt_id == prompt_id)
            .order_by(SystemPromptVersion.version.desc())
        )
        versions = list(result.scalars().all())
        if len(versions) <= keep:
            return 0
        doomed = versions[keep:]
        await self.session.execute(
            delete(SystemPromptVersion).where(
                SystemPromptVersion.prompt_id == prompt_id,
                SystemPromptVersion.version.in_(doomed),
            )
        )
        await self.session.flush()
        return len(doomed)
