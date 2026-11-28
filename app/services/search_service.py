"""Web search through a pool of providers.

A search goes to the first usable provider: the highest priority first, the
providers of one priority in turn. A provider is skipped while it is over a
quota or cooling down after a failure, and when it fails the next one is
tried. Results are cached for a short while, whoever asked.

``search`` never raises: when no provider can answer, the outcome says why.
"""

import hashlib
import itertools
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

import httpx

from app.search_providers import ADAPTERS, ProviderConfig, SearchProviderError, SearchResult

logger = logging.getLogger(__name__)

CACHE_PREFIX = "maestro:search:cache:"
COOLDOWN_PREFIX = "maestro:search:cooldown:"

# Without Redis, cooldowns are kept here: provider id -> when it may be asked again.
_local_cooldowns: Dict[int, float] = {}
_rotation: Dict[int, "itertools.count[int]"] = {}


@dataclass
class SearchOutcome:
    """What a search came to."""

    results: List[SearchResult] = field(default_factory=list)
    provider: Optional[str] = None  # the provider that answered
    cached: bool = False
    error: Optional[str] = None  # why nothing answered
    tried: List[Dict[str, str]] = field(default_factory=list)  # providers that failed first


def _setting(name: str, default: float) -> float:
    from app.services import config_manager

    return config_manager.get_float(f"search.{name}", default)


def cooldown_for(kind: str) -> int:
    """How long a provider is left alone after a failure of this kind, in seconds."""
    defaults = {"rate_limit": ("cooldown_rate_limit_sec", 900), "config": ("cooldown_config_sec", 300)}
    name, default = defaults.get(kind, ("cooldown_transient_sec", 60))
    return max(int(_setting(name, default)), 0)


def is_capped(provider: Any, today: str, month: str) -> bool:
    """Has a provider used up its daily or monthly quota?"""
    if provider.daily_cap is not None and provider.usage_day == today \
            and (provider.usage_day_count or 0) >= provider.daily_cap:
        return True
    return provider.monthly_cap is not None and provider.usage_month == month \
        and (provider.usage_month_count or 0) >= provider.monthly_cap


def rank_providers(
    providers: Iterable[Any], today: str, month: str, cooled_ids: Set[int], turn: int = 0
) -> List[Any]:
    """The providers a search may try, in order.

    Inactive, over-quota and cooling providers are left out. Higher priority
    comes first; providers of the same priority are rotated by ``turn`` so
    that they share the load.
    """
    usable = [
        p for p in providers
        if p.is_active and p.id not in cooled_ids and not is_capped(p, today, month)
    ]
    ordered: List[Any] = []
    for priority in sorted({p.priority for p in usable}, reverse=True):
        tier = sorted((p for p in usable if p.priority == priority), key=lambda p: p.id)
        shift = turn % len(tier)
        ordered.extend(tier[shift:] + tier[:shift])
    return ordered


def cache_key(query: str, count: int) -> str:
    """The cache key of a search."""
    digest = hashlib.sha1(" ".join(query.lower().split()).encode("utf-8")).hexdigest()
    return f"{CACHE_PREFIX}{digest}:{count}"


def _redis() -> Optional[Any]:
    from app import redis as redis_module

    manager = getattr(redis_module, "redis_manager", None)
    if manager is None or not getattr(manager, "_connected", False):
        return None
    return getattr(manager, "redis_client", None)


async def _cooled(ids: Sequence[int]) -> Set[int]:
    client = _redis()
    if client is None:
        now = time.time()
        return {pid for pid in ids if _local_cooldowns.get(pid, 0) > now}
    try:
        values = await client.mget([f"{COOLDOWN_PREFIX}{pid}" for pid in ids]) if ids else []
        return {pid for pid, value in zip(ids, values) if value}
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Search] cooldowns unreadable: {exc}")
        return set()


async def _cool_down(provider_id: int, seconds: int) -> None:
    if seconds <= 0:
        return
    client = _redis()
    if client is None:
        _local_cooldowns[provider_id] = time.time() + seconds
        return
    try:
        await client.setex(f"{COOLDOWN_PREFIX}{provider_id}", seconds, "1")
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Search] cooldown not stored: {exc}")


def _config(provider: Any) -> ProviderConfig:
    from app.crypto import SecretDecryptionError, decrypt_secret

    api_key: Optional[str] = None
    if provider.api_key_encrypted:
        try:
            api_key = decrypt_secret(provider.api_key_encrypted).get("api_key")
        except SecretDecryptionError:
            raise SearchProviderError("config", f"{provider.name}: the stored key cannot be read; enter it again")
    return ProviderConfig(id=provider.id, name=provider.name, kind=provider.kind,
                          base_url=provider.base_url or "", api_key=api_key)


async def has_providers() -> bool:
    """Is there at least one active provider in the pool?"""
    try:
        from app.database import async_session_maker
        from app.repositories.search_provider_repository import SearchProviderRepository

        async with async_session_maker() as session:
            return bool(await SearchProviderRepository(session).list_active())
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[Search] pool unreadable: {exc}")
        return False


async def search(
    query: str, count: int = 10, *, client: Optional[httpx.AsyncClient] = None, use_cache: bool = True
) -> SearchOutcome:
    """Search the web through the pool. Never raises."""
    from app.database import async_session_maker
    from app.repositories.search_provider_repository import SearchProviderRepository

    query = (query or "").strip()
    count = min(max(int(count or 10), 1), 20)
    if not query:
        return SearchOutcome(error="empty query")

    redis = _redis()
    key = cache_key(query, count)
    ttl = int(_setting("cache_ttl_sec", 600))
    if use_cache and redis is not None and ttl > 0:
        try:
            stored = await redis.get(key)
            if stored:
                entry = json.loads(stored)
                return SearchOutcome(
                    results=[SearchResult(**row) for row in entry["results"]],
                    provider=entry.get("provider"), cached=True,
                )
        except Exception as exc:  # noqa: BLE001 — an unreadable entry is a miss
            logger.debug(f"[Search] cache unreadable: {exc}")

    now = datetime.now(timezone.utc)
    today, month = now.strftime("%Y-%m-%d"), now.strftime("%Y-%m")
    outcome = SearchOutcome()
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=_setting("provider_timeout_sec", 15.0), follow_redirects=True)
    try:
        async with async_session_maker() as session:
            repo = SearchProviderRepository(session)
            providers = await repo.list_active()
            if not providers:
                outcome.error = "no search provider is configured"
                return outcome
            cooled = await _cooled([p.id for p in providers])
            turn = next(_rotation.setdefault(0, itertools.count()))
            candidates = rank_providers(providers, today, month, cooled, turn)
            if not candidates:
                outcome.error = "every search provider is over its quota or cooling down"
                return outcome

            for provider in candidates:
                provider_id, name = provider.id, provider.name
                # The quota is taken BEFORE the call; a failed call gives it back.
                if not await repo.reserve_use(provider_id, today, month):
                    await session.commit()
                    continue
                await session.commit()
                try:
                    adapter = ADAPTERS.get(provider.kind)
                    if adapter is None:
                        raise SearchProviderError("config", f"{name}: unknown provider kind '{provider.kind}'")
                    results = await adapter(_config(provider), query, count, client)
                except SearchProviderError as exc:
                    await repo.refund_use(provider_id, today, month)
                    await repo.mark_health(provider_id, "unhealthy", str(exc))
                    await session.commit()
                    await _cool_down(provider_id, cooldown_for(exc.kind))
                    outcome.tried.append({"provider": name, "error": str(exc), "kind": exc.kind})
                    logger.warning(f"[Search] provider '{name}' failed ({exc.kind}): {exc}")
                    continue
                except Exception as exc:  # noqa: BLE001 — an adapter bug must not sink the search
                    await repo.refund_use(provider_id, today, month)
                    await repo.mark_health(provider_id, "unhealthy", f"{type(exc).__name__}: {exc}")
                    await session.commit()
                    outcome.tried.append({"provider": name, "error": str(exc), "kind": "transient"})
                    continue
                await repo.mark_health(provider_id, "healthy")
                await session.commit()
                outcome.results, outcome.provider = results, name
                break
            else:
                outcome.error = "no search provider could answer"
                return outcome
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[Search] pool search failed: {exc}")
        outcome.error = f"search failed: {exc}"
        return outcome
    finally:
        if owns_client:
            await client.aclose()

    if outcome.provider is None:
        outcome.error = outcome.error or "no search provider could answer"
        return outcome
    if use_cache and redis is not None and ttl > 0 and outcome.results:
        try:
            await redis.setex(key, ttl, json.dumps({
                "provider": outcome.provider,
                "results": [{"title": r.title, "url": r.url, "snippet": r.snippet} for r in outcome.results],
            }))
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[Search] result not cached: {exc}")
    return outcome
