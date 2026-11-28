"""Repository for stored provider credentials."""

from typing import Any, List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import Credential, OllamaNode


class CredentialRepository:
    """CRUD for ``Credential`` rows. Secrets arrive and leave already encrypted."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_all(self) -> List[Credential]:
        """Every credential, ordered by name."""
        result = await self.session.execute(select(Credential).order_by(Credential.name))
        return list(result.scalars().all())

    async def list_by_service(self, service_key: str) -> List[Credential]:
        """Credentials of one AI service, ordered by name."""
        result = await self.session.execute(
            select(Credential).where(Credential.service_key == service_key).order_by(Credential.name)
        )
        return list(result.scalars().all())

    async def get_by_id(self, credential_id: int) -> Optional[Credential]:
        """The credential with this id, or ``None``."""
        result = await self.session.execute(
            select(Credential).where(Credential.id == credential_id).limit(1)
        )
        return result.scalar_one_or_none()

    async def get_by_slug(self, slug: str) -> Optional[Credential]:
        """The credential with this slug, or ``None``."""
        result = await self.session.execute(
            select(Credential).where(Credential.slug == slug).limit(1)
        )
        return result.scalar_one_or_none()

    async def create(self, **fields: Any) -> Credential:
        """Insert a credential and return the stored row."""
        row = Credential(**fields)
        self.session.add(row)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def update(self, row: Credential, **fields: Any) -> Credential:
        """Set the given fields; a ``None`` value means "leave unchanged"."""
        for key, value in fields.items():
            if value is not None:
                setattr(row, key, value)
        await self.session.commit()
        await self.session.refresh(row)
        return row

    async def delete(self, row: Credential) -> None:
        """Remove a credential. The caller checks that no node still uses it."""
        await self.session.delete(row)
        await self.session.commit()

    async def count_nodes(self, credential_id: int) -> int:
        """How many nodes (active or not) point at this credential."""
        result = await self.session.execute(
            select(func.count(OllamaNode.id)).where(OllamaNode.credential_id == credential_id)
        )
        return int(result.scalar() or 0)

    async def list_active_node_ids(self, credential_id: int) -> List[int]:
        """Ids of the active nodes that point at this credential."""
        result = await self.session.execute(
            select(OllamaNode.id)
            .where(OllamaNode.credential_id == credential_id, OllamaNode.is_active.is_(True))
            .order_by(OllamaNode.id)
        )
        return [row[0] for row in result.all()]
