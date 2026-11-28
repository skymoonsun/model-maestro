"""Model mapping repository for database operations"""

from typing import Optional, List, Dict, Tuple
from sqlalchemy import select, delete, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models_db import ModelMapping, OllamaNode, model_mapping_nodes


class ModelMappingRepository:
    """Repository for ModelMapping operations"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def sync_mapping_nodes(self, mapping: ModelMapping, node_ids: Optional[List[int]]) -> None:
        """Replace M:N node associations via direct SQL (avoids async lazy-load issues)."""
        await self.session.execute(
            delete(model_mapping_nodes).where(model_mapping_nodes.c.mapping_id == mapping.id)
        )
        if not node_ids:
            return
        uniq = sorted({int(x) for x in node_ids})
        result = await self.session.execute(select(OllamaNode).where(OllamaNode.id.in_(uniq)))
        nodes = list(result.scalars().all())
        found = {n.id for n in nodes}
        missing = set(uniq) - found
        if missing:
            raise ValueError(f"Unknown node id(s): {sorted(missing)}")
        if nodes:
            await self.session.execute(
                insert(model_mapping_nodes).values([
                    {"mapping_id": mapping.id, "node_id": n.id}
                    for n in nodes
                ])
            )

    async def create(
        self,
        display_name: str,
        real_name: str,
        node_ids: Optional[List[int]] = None,
        context_length: Optional[int] = None,
        capabilities: Optional[List[str]] = None,
    ) -> ModelMapping:
        """Create a new model mapping"""
        mapping = ModelMapping(
            display_name=display_name,
            real_name=real_name,
            context_length=context_length,
            capabilities=capabilities,
        )
        self.session.add(mapping)
        await self.session.flush()
        await self.sync_mapping_nodes(mapping, node_ids)
        await self.session.commit()
        await self.session.refresh(mapping)
        return mapping

    async def update(
        self,
        display_name: str,
        real_name: str,
        new_real_name: Optional[str] = None,
        node_ids: Optional[List[int]] = None,
        context_length: Optional[int] = None,
        capabilities: Optional[List[str]] = None,
    ) -> Optional[ModelMapping]:
        """Update the mapping identified by ``display_name`` + ``real_name``"""
        mapping = await self.get_by_display_name(display_name, real_name)
        if not mapping:
            return None

        if new_real_name is not None:
            mapping.real_name = new_real_name
        if context_length is not None:
            mapping.context_length = context_length
        if capabilities is not None:
            mapping.capabilities = capabilities
        if node_ids is not None:
            await self.sync_mapping_nodes(mapping, node_ids)

        await self.session.commit()
        await self.session.refresh(mapping)
        return mapping

    async def upsert(
        self,
        display_name: str,
        real_name: str,
        node_ids: Optional[List[int]] = None,
        context_length: Optional[int] = None,
        capabilities: Optional[List[str]] = None,
    ) -> Tuple[ModelMapping, bool]:
        """Create the ``display_name`` + ``real_name`` mapping or update it. Returns (mapping, is_new)

        A display name can have several mappings; a new real name adds one
        instead of replacing the existing mapping.
        """
        existing = await self.get_by_display_name(display_name, real_name)
        if existing:
            if context_length is not None:
                existing.context_length = context_length
            if capabilities is not None:
                existing.capabilities = capabilities
            if node_ids is not None:
                await self.sync_mapping_nodes(existing, node_ids)
            await self.session.commit()
            await self.session.refresh(existing)
            return existing, False
        mapping = await self.create(display_name, real_name, node_ids, context_length, capabilities)
        return mapping, True

    async def get_by_display_name(
        self, display_name: str, real_name: Optional[str] = None
    ) -> Optional[ModelMapping]:
        """One mapping of a display name: the one with ``real_name``, or its first when not given"""
        stmt = (
            select(ModelMapping)
            .options(selectinload(ModelMapping.nodes))
            .where(ModelMapping.display_name == display_name)
            .order_by(ModelMapping.id)
            .limit(1)
        )
        if real_name is not None:
            stmt = stmt.where(ModelMapping.real_name == real_name)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_display_name(self, display_name: str) -> List[ModelMapping]:
        """Every mapping of a display name, in creation order"""
        result = await self.session.execute(
            select(ModelMapping)
            .options(selectinload(ModelMapping.nodes))
            .where(ModelMapping.display_name == display_name)
            .order_by(ModelMapping.id)
        )
        return list(result.scalars().all())

    async def get_by_real_name(self, real_name: str) -> Optional[ModelMapping]:
        """Get the first mapping with this real name"""
        result = await self.session.execute(
            select(ModelMapping)
            .where(ModelMapping.real_name == real_name)
            .order_by(ModelMapping.id)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_all(self) -> List[ModelMapping]:
        """List all mappings, in creation order"""
        result = await self.session.execute(
            select(ModelMapping).options(selectinload(ModelMapping.nodes)).order_by(ModelMapping.id)
        )
        return list(result.scalars().all())

    async def get_all_as_dict(self) -> Dict[str, str]:
        """Get all mappings as dict {display_name: real_name} (first mapping of each display name)"""
        mappings = await self.list_all()
        out: Dict[str, str] = {}
        for m in mappings:
            out.setdefault(m.display_name, m.real_name)
        return out

    async def get_reverse_dict(self) -> Dict[str, List[str]]:
        """Get all mappings as reverse dict {real_name: [display_name1, display_name2, ...]}"""
        mappings = await self.list_all()
        reverse_dict: Dict[str, List[str]] = {}
        for m in mappings:
            if m.real_name not in reverse_dict:
                reverse_dict[m.real_name] = []
            if m.display_name not in reverse_dict[m.real_name]:
                reverse_dict[m.real_name].append(m.display_name)
        return reverse_dict

    async def get_context_lengths(self) -> Dict[str, int]:
        """Get all context lengths as dict {display_name: context_length}"""
        mappings = await self.list_all()
        out: Dict[str, int] = {}
        for m in mappings:
            if m.context_length:
                out.setdefault(m.display_name, m.context_length)
        return out

    async def get_capabilities_dict(self) -> Dict[str, List[str]]:
        """Get all capabilities as dict {display_name: capabilities}"""
        mappings = await self.list_all()
        out: Dict[str, List[str]] = {}
        for m in mappings:
            if m.capabilities:
                out.setdefault(m.display_name, m.capabilities)
        return out

    async def update_capabilities(
        self, display_name: str, capabilities: List[str], real_name: Optional[str] = None
    ) -> Optional[ModelMapping]:
        """Set the capabilities of a display name.

        Capabilities describe the model the client sees, so without
        ``real_name`` every mapping of the display name is updated. Returns
        the first updated mapping, or None when there is none.
        """
        mappings = await self.list_by_display_name(display_name)
        if real_name is not None:
            mappings = [m for m in mappings if m.real_name == real_name]
        if not mappings:
            return None
        for mapping in mappings:
            mapping.capabilities = capabilities
        await self.session.commit()
        await self.session.refresh(mappings[0])
        return mappings[0]

    async def delete_by_display_name(self, display_name: str, real_name: Optional[str] = None) -> bool:
        """Delete one mapping of a display name, or all of them when ``real_name`` is not given"""
        stmt = delete(ModelMapping).where(ModelMapping.display_name == display_name)
        if real_name is not None:
            stmt = stmt.where(ModelMapping.real_name == real_name)
        result = await self.session.execute(stmt)
        await self.session.commit()
        return result.rowcount > 0

    async def delete(self, display_name: str, real_name: Optional[str] = None) -> bool:
        """Alias for delete_by_display_name"""
        return await self.delete_by_display_name(display_name, real_name)

    async def exists(self, display_name: str, real_name: Optional[str] = None) -> bool:
        """Check if a mapping exists for the display name (and real name, when given)"""
        stmt = select(ModelMapping.id).where(ModelMapping.display_name == display_name).limit(1)
        if real_name is not None:
            stmt = stmt.where(ModelMapping.real_name == real_name)
        result = await self.session.execute(stmt)
        return result.first() is not None
