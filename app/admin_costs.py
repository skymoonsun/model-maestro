"""Admin API for prices and cost reports.

Prices (``/admin/costs/prices``) say what a model costs at a provider;
bindings tie a model on one node to a price; the reports add up what the
logged traffic cost. How a price is found for a request is in ``app.pricing``;
the cost itself is written to the request log by the background log writer.

All reports take the same filters and work on UTC days.
"""

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from app.auth import verify_admin
from app.database import async_session_maker
from app.models_db import ModelPrice, OllamaNode, User
from app.pricing import normalize_model_key, price_manager
from app.repositories.audit_log_repository import AuditLogRepository
from app.repositories.cost_report_repository import CostReportRepository, CostWindow
from app.repositories.price_repository import PriceRepository
from app.services import cost_service
from app.services.cost_service import fetch_catalog  # noqa: F401 — the sync endpoint's fetcher

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/costs", tags=["Admin - Costs"])

BILLING_MODES = ("usage", "flat", "local")


# --- prices ---------------------------------------------------------------------

class PriceRequest(BaseModel):
    """A price an admin sets. Amounts are USD per one million tokens."""

    provider_key: str = Field(default="", max_length=100)  # "" = wherever the model is served
    model_key: str = Field(max_length=255)
    display_name: Optional[str] = Field(default=None, max_length=255)
    input_per_1m: Optional[float] = Field(default=None, ge=0)
    output_per_1m: Optional[float] = Field(default=None, ge=0)
    cache_read_per_1m: Optional[float] = Field(default=None, ge=0)
    cache_write_per_1m: Optional[float] = Field(default=None, ge=0)
    billing_mode: str = "usage"

    @field_validator("billing_mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        if value not in BILLING_MODES:
            raise ValueError(f"billing_mode must be one of {', '.join(BILLING_MODES)}")
        return value


class PriceResponse(BaseModel):
    id: int
    provider_key: str
    model_key: str
    display_name: Optional[str] = None
    input_per_1m: Optional[float] = None
    output_per_1m: Optional[float] = None
    cache_read_per_1m: Optional[float] = None
    cache_write_per_1m: Optional[float] = None
    billing_mode: str
    source: str
    updated_at: Optional[str] = None


class PriceListResponse(BaseModel):
    total: int
    items: List[PriceResponse]


def _amount(value: Any) -> Optional[float]:
    return float(value) if value is not None else None


def _price_response(row: ModelPrice) -> PriceResponse:
    changed = row.updated_at or row.created_at
    return PriceResponse(
        id=row.id, provider_key=row.provider_key or "", model_key=row.model_key, display_name=row.display_name,
        input_per_1m=_amount(row.input_per_1m), output_per_1m=_amount(row.output_per_1m),
        cache_read_per_1m=_amount(row.cache_read_per_1m), cache_write_per_1m=_amount(row.cache_write_per_1m),
        billing_mode=row.billing_mode or "usage", source=row.source or "manual",
        updated_at=changed.isoformat() if hasattr(changed, "isoformat") else None,
    )


@router.get("/prices", response_model=PriceListResponse)
async def list_prices(
    search: Optional[str] = Query(None, description="Part of a model name"),
    provider_key: Optional[str] = Query(None),
    source: Optional[str] = Query(None, description="'manual' or the catalog a row came from"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    admin: str = Depends(verify_admin),
) -> PriceListResponse:
    """A page of the price table."""
    async with async_session_maker() as session:
        rows, total = await PriceRepository(session).list_prices(search, provider_key, source, limit, offset)
        return PriceListResponse(total=total, items=[_price_response(row) for row in rows])


@router.post("/prices", response_model=PriceResponse, status_code=201)
async def save_price(payload: PriceRequest, admin: str = Depends(verify_admin)) -> PriceResponse:
    """Set the price of a model at a provider. Replaces the existing one; a catalog sync will not touch it."""
    model_key = normalize_model_key(payload.model_key)
    if not model_key:
        raise HTTPException(status_code=422, detail="model_key is required")
    provider_key = normalize_model_key(payload.provider_key)
    async with async_session_maker() as session:
        row = await PriceRepository(session).save_manual(
            provider_key, model_key, payload.model_dump(exclude={"provider_key", "model_key"}))
        await AuditLogRepository(session).create(
            action="set_model_price", entity_type="model_price", entity_id=str(row.id),
            details={"provider_key": provider_key, "model_key": model_key,
                     "input_per_1m": payload.input_per_1m, "output_per_1m": payload.output_per_1m,
                     "billing_mode": payload.billing_mode},
        )
        response = _price_response(row)
        await session.commit()
    await price_manager.reload()
    return response


@router.delete("/prices/{price_id}", status_code=204)
async def delete_price(price_id: int, admin: str = Depends(verify_admin)) -> None:
    """Delete a price and every binding to it."""
    async with async_session_maker() as session:
        if not await PriceRepository(session).delete_price(price_id):
            raise HTTPException(status_code=404, detail="Price not found")
        await AuditLogRepository(session).create(
            action="delete_model_price", entity_type="model_price", entity_id=str(price_id))
        await session.commit()
    await price_manager.reload()


@router.post("/prices/sync")
async def sync_prices(admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Read the public price catalog (``PRICE_CATALOG_URL``) into the price table.

    Adds new models and updates catalog rows; prices set by an admin stay.
    """
    try:
        counts = await cost_service.sync_catalog(fetch=fetch_catalog)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Costs] price catalog sync failed: {exc}")
        raise HTTPException(status_code=502, detail=f"The price catalog could not be read: {exc}")
    return counts


# --- bindings -------------------------------------------------------------------

class BindingRequest(BaseModel):
    node_id: int
    model_name: str = Field(max_length=255)
    price_id: Optional[int] = None  # null removes the binding


async def _binding_rows(session: Any) -> List[Dict[str, Any]]:
    bindings = await PriceRepository(session).list_bindings()
    node_names = {row[0]: row[1] for row in (await session.execute(select(OllamaNode.id, OllamaNode.name))).all()}
    prices = {row.id: row for row in (await session.execute(select(ModelPrice))).scalars().all()}
    return [
        {
            "node_id": b.node_id, "node_name": node_names.get(b.node_id), "model_name": b.model_name,
            "price_id": b.price_id,
            "price": _price_response(prices[b.price_id]).model_dump() if b.price_id in prices else None,
        }
        for b in bindings
    ]


@router.get("/bindings")
async def list_bindings(admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Every model-on-a-node that is tied to a price."""
    async with async_session_maker() as session:
        return await _binding_rows(session)


@router.put("/bindings")
async def set_binding(payload: BindingRequest, admin: str = Depends(verify_admin)) -> Optional[Dict[str, Any]]:
    """Charge a model on a node at a given price, whatever its provider's price is; ``price_id: null`` undoes it."""
    model_name = normalize_model_key(payload.model_name)
    if not model_name:
        raise HTTPException(status_code=422, detail="model_name is required")
    async with async_session_maker() as session:
        repo = PriceRepository(session)
        node = (await session.execute(
            select(OllamaNode.id).where(OllamaNode.id == payload.node_id).limit(1))).first()
        if node is None:
            raise HTTPException(status_code=404, detail="Node not found")
        if payload.price_id is not None and await repo.get_price(payload.price_id) is None:
            raise HTTPException(status_code=404, detail="Price not found")
        await repo.set_binding(payload.node_id, model_name, payload.price_id)
        await AuditLogRepository(session).create(
            action="set_model_price_binding", entity_type="node", entity_id=str(payload.node_id),
            details={"model_name": model_name, "price_id": payload.price_id},
        )
        rows = await _binding_rows(session)
        await session.commit()
    await price_manager.reload()
    return next((r for r in rows if r["node_id"] == payload.node_id and r["model_name"] == model_name), None)


# --- reports --------------------------------------------------------------------

class CostFilter(BaseModel):
    """What every report can be narrowed to."""

    days: int = Field(default=30, ge=1, le=365)
    start: Optional[str] = None  # YYYY-MM-DD (UTC), inclusive; with it ``days`` is ignored
    end: Optional[str] = None  # YYYY-MM-DD (UTC), inclusive; default today
    user: Optional[str] = None
    node_id: Optional[int] = None  # 0 = requests no node is known for
    model: Optional[str] = None
    group: Optional[str] = None


def cost_filter(
    days: int = Query(30, ge=1, le=365),
    start: Optional[str] = Query(None, description="YYYY-MM-DD (UTC), inclusive; replaces days"),
    end: Optional[str] = Query(None, description="YYYY-MM-DD (UTC), inclusive; default today"),
    user: Optional[str] = Query(None),
    node_id: Optional[int] = Query(None, ge=0, description="0 = requests no node is known for"),
    model: Optional[str] = Query(None),
    group: Optional[str] = Query(None),
) -> CostFilter:
    return CostFilter(days=days, start=start, end=end, user=user, node_id=node_id, model=model, group=group)


def _day(text: str, name: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name} must be a date like 2026-01-31")


async def _window(session: Any, spec: CostFilter) -> Optional[CostWindow]:
    """The rows a filter selects; None when it names a user that does not exist (nothing matches)."""
    now = datetime.now(timezone.utc)
    if spec.start or spec.end:
        last = _day(spec.end, "end") if spec.end else now.date()
        first = _day(spec.start, "start") if spec.start else last - timedelta(days=spec.days - 1)
        if first > last:
            raise HTTPException(status_code=422, detail="start is after end")
        if (last - first).days > 366:
            raise HTTPException(status_code=422, detail="the range is longer than a year")
        start = datetime.combine(first, time.min, tzinfo=timezone.utc)
        end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=timezone.utc)
    else:
        start, end = now - timedelta(days=spec.days), now + timedelta(seconds=1)
    user_id: Optional[int] = None
    if spec.user:
        found = (await session.execute(select(User.id).where(User.username == spec.user).limit(1))).first()
        if found is None:
            return None
        user_id = found[0]
    return CostWindow(start=start, end=end, user_id=user_id, node_id=spec.node_id,
                      model=spec.model or None, group=spec.group or None)


_NOTHING = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "cached_tokens": 0, "cost_usd": 0.0, "unpriced_requests": 0, "by_billing_mode": {}}


@router.get("/summary")
async def cost_summary(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Requests, tokens and cost of the window, with a split by billing mode."""
    async with async_session_maker() as session:
        selected = await _window(session, window)
        return dict(_NOTHING) if selected is None else await CostReportRepository(session).totals(selected)


async def _breakdown(window: CostFilter, by: str) -> List[Dict[str, Any]]:
    async with async_session_maker() as session:
        selected = await _window(session, window)
        return [] if selected is None else await CostReportRepository(session).grouped(selected, by)


@router.get("/by-model")
async def cost_by_model(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Cost per model, dearest first."""
    return await _breakdown(window, "model")


@router.get("/by-group")
async def cost_by_group(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Cost per model group; ``group: null`` is traffic that named a model directly."""
    return await _breakdown(window, "group")


@router.get("/by-node")
async def cost_by_node(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Cost per node; ``node_id: null`` is traffic no node is known for (it failed before one answered)."""
    return await _breakdown(window, "node")


@router.get("/by-user")
async def cost_by_user(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Cost per user, dearest first."""
    return await _breakdown(window, "user")


@router.get("/daily")
async def cost_daily(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """One row per UTC day of the window, days without traffic included."""
    async with async_session_maker() as session:
        selected = await _window(session, window)
        return [] if selected is None else await CostReportRepository(session).daily(selected)


@router.get("/unpriced")
async def cost_unpriced(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> List[Dict[str, Any]]:
    """Models that used tokens but have no price — what to price next."""
    async with async_session_maker() as session:
        selected = await _window(session, window)
        return [] if selected is None else await CostReportRepository(session).unpriced(selected)


@router.get("/cache")
async def cost_cache(window: CostFilter = Depends(cost_filter), admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """How many requests the response cache answered and what asking a model would have cost.

    A hit whose model has no price counts as a hit but adds nothing to the saving.
    """
    async with async_session_maker() as session:
        selected = await _window(session, window)
        if selected is None:
            return {"requests": 0, "hits": 0, "hit_rate": 0.0, "cost_saved_usd": 0.0}
        return await CostReportRepository(session).cache(selected)


# --- pricing what already happened ----------------------------------------------

class RepriceRequest(BaseModel):
    days: int = Field(default=30, ge=1, le=365)
    limit: int = Field(default=2000, ge=1, le=10000)
    after_id: int = Field(default=0, ge=0)


@router.post("/reprice")
async def reprice(payload: RepriceRequest, admin: str = Depends(verify_admin)) -> Dict[str, Any]:
    """Give a cost to logged requests that have none, now that their model may have a price.

    Works through at most ``limit`` rows per call; pass the returned
    ``next_after_id`` back until ``remaining`` is 0. Rows that already have a
    cost are never changed.
    """
    now = datetime.now(timezone.utc)
    window = CostWindow(start=now - timedelta(days=payload.days), end=now + timedelta(seconds=1))
    async with async_session_maker() as session:
        repo = CostReportRepository(session)
        rows = await repo.rows_without_cost(window, payload.after_id, payload.limit)
        updated = await cost_service.reprice_rows(session, rows)
        last_id = rows[-1].id if rows else payload.after_id
        await session.commit()
        remaining = await repo.count_without_cost(window, last_id)
    return {"examined": len(rows), "updated": updated, "remaining": remaining, "next_after_id": last_id}
