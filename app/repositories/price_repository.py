"""Data access for model prices and price bindings."""

from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import ModelPrice, ModelPriceBinding

PRICE_FIELDS = (
    "display_name", "input_per_1m", "output_per_1m", "cache_read_per_1m", "cache_write_per_1m", "billing_mode",
)


def _like(text: str) -> str:
    """A LIKE pattern that matches ``text`` literally anywhere."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PriceRepository:
    """Repository for ``model_prices`` and ``model_price_bindings``."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def all_prices(self) -> List[ModelPrice]:
        """Every price row."""
        return list((await self.session.execute(select(ModelPrice))).scalars().all())

    async def all_bindings(self) -> List[ModelPriceBinding]:
        """Every binding."""
        return list((await self.session.execute(select(ModelPriceBinding))).scalars().all())

    async def list_prices(
        self,
        search: Optional[str] = None,
        provider_key: Optional[str] = None,
        source: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Tuple[List[ModelPrice], int]:
        """A page of prices, ordered by provider and model, with the total that matches."""
        conditions = []
        if search:
            pattern = _like(search.strip().lower())
            conditions.append(or_(
                func.lower(ModelPrice.model_key).like(pattern, escape="\\"),
                func.lower(func.coalesce(ModelPrice.display_name, "")).like(pattern, escape="\\"),
            ))
        if provider_key is not None:
            conditions.append(ModelPrice.provider_key == provider_key)
        if source is not None:
            conditions.append(ModelPrice.source == source)
        total = (await self.session.execute(
            select(func.count(ModelPrice.id)).where(*conditions))).scalar() or 0
        rows = (await self.session.execute(
            select(ModelPrice).where(*conditions)
            .order_by(ModelPrice.provider_key, ModelPrice.model_key).limit(limit).offset(offset)
        )).scalars().all()
        return list(rows), int(total)

    async def get_price(self, price_id: int) -> Optional[ModelPrice]:
        """A price by id."""
        return (await self.session.execute(
            select(ModelPrice).where(ModelPrice.id == price_id))).scalar_one_or_none()

    async def get_by_key(self, provider_key: str, model_key: str) -> Optional[ModelPrice]:
        """The price of a model at a provider."""
        return (await self.session.execute(
            select(ModelPrice).where(ModelPrice.provider_key == provider_key, ModelPrice.model_key == model_key)
        )).scalar_one_or_none()

    async def save_manual(self, provider_key: str, model_key: str, fields: Dict[str, Any]) -> ModelPrice:
        """Create or replace the price of a model at a provider as an admin's own."""
        row = await self.get_by_key(provider_key, model_key)
        if row is None:
            row = ModelPrice(provider_key=provider_key, model_key=model_key)
            self.session.add(row)
        for name in PRICE_FIELDS:
            setattr(row, name, fields.get(name))
        row.billing_mode = fields.get("billing_mode") or "usage"
        row.source = "manual"
        await self.session.flush()
        return row

    async def delete_price(self, price_id: int) -> bool:
        """Delete a price (its bindings go with it). False when there is no such price."""
        row = await self.get_price(price_id)
        if row is None:
            return False
        # Explicit: SQLite does not enforce the cascade, and the ORM is not told about the relationship.
        await self.session.execute(delete(ModelPriceBinding).where(ModelPriceBinding.price_id == price_id))
        await self.session.delete(row)
        await self.session.flush()
        return True

    async def apply_catalog(self, rows: Sequence[Dict[str, Any]], source: str) -> Dict[str, int]:
        """Write catalog prices: new rows are created, catalog rows updated, manual rows left alone.

        Returns:
            counts: ``created``, ``updated``, ``unchanged``, ``kept_manual``.
        """
        existing = {(p.provider_key, p.model_key): p for p in await self.all_prices()}
        counts = {"created": 0, "updated": 0, "unchanged": 0, "kept_manual": 0}
        for row in rows:
            key = (row["provider_key"], row["model_key"])
            current = existing.get(key)
            if current is None:
                created = ModelPrice(source=source, billing_mode="usage", **row)
                self.session.add(created)
                existing[key] = created
                counts["created"] += 1
            elif current.source == "manual":
                counts["kept_manual"] += 1
            else:
                changed = False
                for name in ("display_name", "input_per_1m", "output_per_1m",
                             "cache_read_per_1m", "cache_write_per_1m"):
                    old, new = getattr(current, name), row.get(name)
                    same = (old == new) if (old is None or new is None or name == "display_name") \
                        else (float(old) == float(new))
                    if not same:
                        setattr(current, name, new)
                        changed = True
                if current.source != source:
                    current.source = source
                    changed = True
                counts["updated" if changed else "unchanged"] += 1
        await self.session.flush()
        return counts

    async def list_bindings(self) -> List[ModelPriceBinding]:
        """Every binding, ordered by node and model."""
        return list((await self.session.execute(
            select(ModelPriceBinding).order_by(ModelPriceBinding.node_id, ModelPriceBinding.model_name)
        )).scalars().all())

    async def set_binding(self, node_id: int, model_name: str, price_id: Optional[int]) -> Optional[ModelPriceBinding]:
        """Tie a model on a node to a price; ``price_id=None`` removes the tie."""
        row = (await self.session.execute(
            select(ModelPriceBinding).where(
                ModelPriceBinding.node_id == node_id, ModelPriceBinding.model_name == model_name)
        )).scalar_one_or_none()
        if price_id is None:
            if row is not None:
                await self.session.delete(row)
                await self.session.flush()
            return None
        if row is None:
            row = ModelPriceBinding(node_id=node_id, model_name=model_name, price_id=price_id)
            self.session.add(row)
        else:
            row.price_id = price_id
        await self.session.flush()
        return row
