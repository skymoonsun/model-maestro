"""Putting a cost on request-log rows.

Runs in the background log writer (and when an admin reprices old rows),
never on the request path. A row is priced from the model it names and the
node that served it; see ``app.pricing`` for how the price is found.
"""

import logging
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models_db import OllamaNode
from app.pricing import PriceManager, compute_cost, price_manager
from app.upstream_urls import same_base

logger = logging.getLogger(__name__)

# Every row of one bulk insert must carry the same keys.
NO_COST: Dict[str, Any] = {
    "node_id": None, "cached_tokens": None, "cost_usd": None,
    "price_input_per_1m": None, "price_output_per_1m": None, "billing_mode": None,
    "cost_saved_usd": None,
}


async def load_nodes(session: AsyncSession) -> List[Dict[str, Any]]:
    """What pricing needs to know about every node, inactive ones included (old rows name them too)."""
    rows = (await session.execute(
        select(OllamaNode.id, OllamaNode.base_url, OllamaNode.node_type, OllamaNode.service_key)
    )).all()
    return [
        {"node_id": row[0], "base_url": row[1], "node_type": row[2], "service_key": row[3]}
        for row in rows
    ]


def node_for_base_url(nodes: List[Dict[str, Any]], base_url: Optional[str]) -> Optional[Dict[str, Any]]:
    """The node behind an upstream address, or None.

    Known limit: two nodes with the same address cannot be told apart here;
    the first one is taken.
    """
    if not base_url:
        return None
    return next((node for node in nodes if same_base(node["base_url"], base_url)), None)


def _names_for(model_name: Optional[str], node: Optional[Mapping[str, Any]]) -> List[Optional[str]]:
    """The logged name, and the name the node knows the model by when a mapping says so."""
    names: List[Optional[str]] = [model_name]
    if model_name and node is not None:
        try:
            from app.config import model_mapper

            real = model_mapper.get_real_model_name_for_node(model_name, node.get("node_id"))
            if real and real != model_name:
                names.append(real)
        except Exception:  # noqa: BLE001 — mappings not loaded: the logged name alone
            pass
    return names


def saved_fields(
    saved: Any, nodes: List[Dict[str, Any]], manager: PriceManager = price_manager
) -> Dict[str, Any]:
    """The cost columns of a response-cache hit: it cost nothing, and saved what the original answer cost."""
    fields = dict(NO_COST)
    fields["cost_usd"] = Decimal(0)
    fields["billing_mode"] = "cache"  # not "unpriced": nothing was asked of a model
    if not isinstance(saved, Mapping):
        return fields
    node = node_for_base_url(nodes, saved.get("served_base_url"))
    price, _ = manager.resolve(_names_for(saved.get("model"), node), node)
    fields["cost_saved_usd"] = compute_cost(
        saved.get("prompt_tokens") or 0, saved.get("completion_tokens") or 0, price)
    return fields


def cost_fields(
    model_name: Optional[str],
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: Optional[int],
    node: Optional[Mapping[str, Any]],
    manager: PriceManager = price_manager,
) -> Dict[str, Any]:
    """The cost columns of one log row."""
    fields = dict(NO_COST)
    fields["node_id"] = node.get("node_id") if node is not None else None
    fields["cached_tokens"] = cached_tokens if isinstance(cached_tokens, int) and cached_tokens >= 0 else None
    price, reason = manager.resolve(_names_for(model_name, node), node)
    if price is not None:
        fields["cost_usd"] = compute_cost(prompt_tokens, completion_tokens, price, fields["cached_tokens"] or 0)
        fields["price_input_per_1m"] = price.input_per_1m
        fields["price_output_per_1m"] = price.output_per_1m
        fields["billing_mode"] = price.billing_mode
    elif reason in ("local", "flat"):
        fields["cost_usd"] = Decimal(0)
        fields["billing_mode"] = reason
    return fields


async def price_log_rows(session: AsyncSession, rows: List[Dict[str, Any]], raw: List[Dict[str, Any]]) -> None:
    """Add the cost columns to rows about to be inserted.

    ``raw`` holds, for each row, the queued log it was built from
    (``served_base_url``, ``cached_tokens``). Never raises: a row that cannot
    be priced is written without a cost rather than not at all.
    """
    nodes: List[Dict[str, Any]] = []
    try:
        await price_manager.ensure_loaded()
        if any(
            entry.get("served_base_url") or (entry.get("cache_saved") or {}).get("served_base_url")
            for entry in raw
        ):
            nodes = await load_nodes(session)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Cost] prices or nodes unavailable, rows are written without a cost: {exc}")
        for row in rows:
            row.update(NO_COST)
        return

    for row, entry in zip(rows, raw):
        try:
            if entry.get("cache_status") == "hit":
                row.update(saved_fields(entry.get("cache_saved"), nodes))
                continue
            row.update(cost_fields(
                row.get("model_name"), row.get("prompt_tokens") or 0, row.get("completion_tokens") or 0,
                entry.get("cached_tokens"), node_for_base_url(nodes, entry.get("served_base_url")),
            ))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Cost] row for {row.get('model_name')!r} not priced: {exc}")
            row.update(NO_COST)


async def fetch_catalog(url: str, timeout: float) -> Any:
    """Download a public price catalog (JSON)."""
    import httpx

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        response = await client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()


def catalog_source(url: str) -> str:
    """The name catalog rows are marked with: the catalog's host."""
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "catalog")[:32]


async def sync_catalog(fetch: Any = None) -> Dict[str, int]:
    """Read the configured public catalog into ``model_prices`` and reload the prices in memory.

    Prices an admin entered are never overwritten. Raises whatever the fetch
    raises; nothing is written in that case.
    """
    from app.config import get_settings
    from app.database import async_session_maker
    from app.pricing import prices_from_catalog
    from app.repositories.price_repository import PriceRepository

    settings = get_settings()
    catalog = await (fetch or fetch_catalog)(settings.price_catalog_url, 60.0)
    rows = prices_from_catalog(catalog)
    async with async_session_maker() as session:
        counts = await PriceRepository(session).apply_catalog(rows, catalog_source(settings.price_catalog_url))
        await session.commit()
    await price_manager.reload()
    counts["priced_models"] = len(rows)
    return counts


async def reprice_rows(session: AsyncSession, rows: List[Any]) -> int:
    """Give a cost to stored rows that have none; returns how many got one.

    A row that already has a cost is not this function's business: what a
    request cost when it was served is history.
    """
    await price_manager.reload()
    nodes = {node["node_id"]: node for node in await load_nodes(session)}
    updated = 0
    for row in rows:
        fields = cost_fields(
            row.model_name, row.prompt_tokens or 0, row.completion_tokens or 0,
            row.cached_tokens, nodes.get(row.node_id),
        )
        if fields["cost_usd"] is None:
            continue
        row.cost_usd = fields["cost_usd"]
        row.price_input_per_1m = fields["price_input_per_1m"]
        row.price_output_per_1m = fields["price_output_per_1m"]
        row.billing_mode = fields["billing_mode"]
        updated += 1
    await session.flush()
    return updated
