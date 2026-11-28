"""What a model costs on a node, and what a request cost.

Prices live in ``model_prices``, per provider and model, in USD per one
million tokens. They come from two places: an admin enters them, or they are
read from a public catalog (``prices_from_catalog``). A node's provider is
derived from its service, else from the host it talks to.

The price of one request is found in this order (``PriceManager.resolve``):

1. a binding — an admin tied this model on this node to a price;
2. the price of the node's own provider for the model;
3. a price entered for any provider (``provider_key == ""``);
4. nothing: the request is ``local`` (a self-hosted node), ``flat`` (a
   subscription, not billed per token) or ``unpriced``.

Another provider's price is never borrowed: the same model costs different
amounts in different places. A self-hosted node is free unless an admin says
otherwise — a catalog row that happens to share its model's name is not that.

Pure module apart from ``PriceManager.ensure_loaded`` / ``reload``, which read
the tables. Cost is computed by the background log writer, not on the request
path.
"""

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

MILLION = Decimal(1_000_000)

# The node types that are served by the operator's own hardware ...
LOCAL_NODE_TYPES = ("ollama", "vllm")
# ... and those paid for by subscription rather than per token.
FLAT_NODE_TYPES = ("antigravity", "cursor")

# A service of the catalog (app/ai_services.py) -> its key in the price catalog.
_SERVICE_PROVIDERS = {
    "together": "togetherai",
    "fireworks": "fireworks-ai",
    "bedrock": "amazon-bedrock",
}
_NODE_TYPE_PROVIDERS = {"bedrock": "amazon-bedrock"}
# Hosts of well-known APIs, for nodes that name no service.
_HOST_PROVIDERS = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "google",
    "api.groq.com": "groq",
    "api.mistral.ai": "mistral",
    "api.deepseek.com": "deepseek",
    "api.x.ai": "xai",
    "openrouter.ai": "openrouter",
    "api.together.xyz": "togetherai",
    "api.fireworks.ai": "fireworks-ai",
    "api.deepinfra.com": "deepinfra",
    "api.perplexity.ai": "perplexity",
    "integrate.api.nvidia.com": "nvidia",
    "api.cerebras.ai": "cerebras",
}
# Services that say nothing about who is behind the node.
_ANONYMOUS_SERVICES = ("custom", "vllm", "ollama")


@dataclass(frozen=True)
class Price:
    """One row of ``model_prices``."""

    id: Optional[int]
    provider_key: str
    model_key: str
    input_per_1m: Optional[Decimal] = None
    output_per_1m: Optional[Decimal] = None
    cache_read_per_1m: Optional[Decimal] = None
    cache_write_per_1m: Optional[Decimal] = None
    billing_mode: str = "usage"  # usage | flat | local
    source: str = "manual"  # manual | catalog source name


def normalize_model_key(name: Optional[str]) -> str:
    """The form model names are stored and compared in."""
    return str(name or "").strip().lower()


def model_key_candidates(name: Optional[str]) -> List[str]:
    """The names a model may be priced under, most specific first.

    ``vendor/model`` is also tried as ``model``. A ``:tag`` is kept: a tagged
    variant (``x:free``, ``x:70b``) is a different product from ``x``.
    """
    key = normalize_model_key(name)
    if not key:
        return []
    short = key.rsplit("/", 1)[-1]
    return [key] if short == key or not short else [key, short]


def _host(base_url: Optional[str]) -> str:
    try:
        return (urlparse(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return ""


def provider_key_for_node(node_type: Optional[str], service_key: Optional[str], base_url: Optional[str]) -> str:
    """The provider whose prices apply to a node."""
    if service_key and service_key not in _ANONYMOUS_SERVICES:
        return _SERVICE_PROVIDERS.get(service_key, service_key)
    if node_type in _NODE_TYPE_PROVIDERS:
        return _NODE_TYPE_PROVIDERS[node_type]
    host = _host(base_url)
    if host in _HOST_PROVIDERS:
        return _HOST_PROVIDERS[host]
    if node_type in LOCAL_NODE_TYPES or node_type in FLAT_NODE_TYPES:
        return str(node_type)
    return host or str(node_type or "")


def billing_mode_for_node(node_type: Optional[str], base_url: Optional[str]) -> Optional[str]:
    """``local`` / ``flat`` for a node that is not billed per token, else None.

    A vLLM-typed node that points at a known paid API is billed like that API.
    """
    if node_type in FLAT_NODE_TYPES:
        return "flat"
    if node_type in LOCAL_NODE_TYPES and _host(base_url) not in _HOST_PROVIDERS:
        return "local"
    return None


def compute_cost(
    prompt_tokens: int, completion_tokens: int, price: Optional[Price], cached_tokens: int = 0
) -> Optional[Decimal]:
    """The cost of a request in USD, or None when there is no price.

    ``cached_tokens`` is the part of ``prompt_tokens`` the provider read from
    its prompt cache; it is charged at the cache-read price when the price has
    one.
    """
    if price is None:
        return None
    if price.billing_mode != "usage":
        return Decimal(0)
    prompt = max(int(prompt_tokens or 0), 0)
    completion = max(int(completion_tokens or 0), 0)
    cached = min(max(int(cached_tokens or 0), 0), prompt)
    input_price = price.input_per_1m or Decimal(0)
    cached_price = price.cache_read_per_1m if price.cache_read_per_1m is not None else input_price
    total = (
        (prompt - cached) * input_price
        + cached * cached_price
        + completion * (price.output_per_1m or Decimal(0))
    )
    return total / MILLION


def cached_tokens_from_usage(usage: Any) -> Optional[int]:
    """Prompt tokens served from the provider's cache, as its ``usage`` block reports them."""
    if not isinstance(usage, Mapping):
        return None
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = usage.get(details_key)
        if isinstance(details, Mapping) and _is_count(details.get("cached_tokens")):
            return int(details["cached_tokens"])
    for key in ("cache_read_input_tokens", "prompt_cache_hit_tokens"):
        if _is_count(usage.get(key)):
            return int(usage[key])
    return None


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def prices_from_catalog(catalog: Any) -> List[Dict[str, Any]]:
    """Price rows out of a public catalog shaped ``{provider: {"models": {id: {"cost": {...}}}}}``.

    Models without a price are left out; a price of zero is a price.
    """
    rows: List[Dict[str, Any]] = []
    if not isinstance(catalog, Mapping):
        return rows
    for provider_key, provider in catalog.items():
        models = provider.get("models") if isinstance(provider, Mapping) else None
        if not isinstance(models, Mapping):
            continue
        for model_id, model in models.items():
            cost = model.get("cost") if isinstance(model, Mapping) else None
            if not isinstance(cost, Mapping):
                continue
            input_price, output_price = _decimal(cost.get("input")), _decimal(cost.get("output"))
            if input_price is None and output_price is None:
                continue
            name = model.get("name")
            rows.append({
                "provider_key": normalize_model_key(provider_key),
                "model_key": normalize_model_key(model_id),
                "display_name": str(name)[:255] if isinstance(name, str) and name else None,
                "input_per_1m": input_price,
                "output_per_1m": output_price,
                "cache_read_per_1m": _decimal(cost.get("cache_read")),
                "cache_write_per_1m": _decimal(cost.get("cache_write")),
            })
    return rows


class PriceManager:
    """The price tables in memory, for the log writer."""

    def __init__(self) -> None:
        self._by_id: Dict[int, Price] = {}
        self._by_key: Dict[Tuple[str, str], Price] = {}
        self._bindings: Dict[Tuple[int, str], int] = {}
        self._loaded = False

    def index(self, prices: Iterable[Price], bindings: Optional[Mapping[Tuple[int, str], int]] = None) -> None:
        """Replace what is known with these prices and ``(node id, model) -> price id`` bindings."""
        self._by_id = {}
        self._by_key = {}
        for price in prices:
            if price.id is not None:
                self._by_id[int(price.id)] = price
            self._by_key[(price.provider_key or "", normalize_model_key(price.model_key))] = price
        self._bindings = {
            (int(node_id), normalize_model_key(model)): int(price_id)
            for (node_id, model), price_id in (bindings or {}).items()
        }
        self._loaded = True

    async def ensure_loaded(self) -> None:
        """Load the tables once; a failed load is tried again on the next call."""
        if not self._loaded:
            await self.reload()

    async def reload(self) -> None:
        """Read prices and bindings from the database."""
        try:
            from app.database import async_session_maker
            from app.repositories.price_repository import PriceRepository

            async with async_session_maker() as session:
                repo = PriceRepository(session)
                rows = await repo.all_prices()
                bindings = await repo.all_bindings()
            self.index(
                [price_from_row(row) for row in rows],
                {(b.node_id, b.model_name): b.price_id for b in bindings},
            )
        except Exception as exc:  # noqa: BLE001 — keep what was loaded before
            logger.warning(f"[Pricing] prices could not be loaded: {exc}")

    def get(self, price_id: Optional[int]) -> Optional[Price]:
        """A price by id."""
        return self._by_id.get(int(price_id)) if price_id is not None else None

    def resolve(
        self, model_names: Sequence[Optional[str]], node: Optional[Mapping[str, Any]]
    ) -> Tuple[Optional[Price], str]:
        """The price of a model on a node and why: ``(price, reason)``.

        ``model_names`` are the names the model goes by (the logged name, the
        node's real name), tried in order. ``node`` carries ``node_id``,
        ``node_type``, ``service_key`` and ``base_url``; None when the node
        that served the request is not known.

        Reasons: ``bound``, ``catalog``, ``any_provider`` with a price;
        ``local``, ``flat``, ``unpriced`` without.
        """
        candidates: List[str] = []
        for name in model_names:
            for candidate in model_key_candidates(name):
                if candidate not in candidates:
                    candidates.append(candidate)

        if node is None:
            return self._first(("",), candidates, "any_provider")

        node_id = node.get("node_id")
        if node_id is not None:
            for name in model_names:
                bound = self._by_id.get(self._bindings.get((int(node_id), normalize_model_key(name)), -1))
                if bound is not None:
                    return bound, "bound"

        node_type, base_url = node.get("node_type"), node.get("base_url")
        provider = provider_key_for_node(node_type, node.get("service_key"), base_url)
        not_per_token = billing_mode_for_node(node_type, base_url)
        if not_per_token == "local":
            # Only what an admin entered for this kind of node counts.
            for candidate in candidates:
                price = self._by_key.get((provider, candidate))
                if price is not None and price.source == "manual":
                    return price, "catalog"
            return None, "local"

        price, reason = self._first((provider,), candidates, "catalog")
        if price is None:
            price, reason = self._first(("",), candidates, "any_provider")
        if price is None and not_per_token == "flat":
            return None, "flat"
        return price, reason

    def _first(
        self, providers: Sequence[str], candidates: Sequence[str], reason: str
    ) -> Tuple[Optional[Price], str]:
        for provider in providers:
            for candidate in candidates:
                price = self._by_key.get((provider, candidate))
                if price is not None:
                    return price, reason
        return None, "unpriced"


def price_from_row(row: Any) -> Price:
    """A ``ModelPrice`` row as the value the manager works with."""
    return Price(
        id=row.id,
        provider_key=row.provider_key or "",
        model_key=normalize_model_key(row.model_key),
        input_per_1m=_decimal(row.input_per_1m),
        output_per_1m=_decimal(row.output_per_1m),
        cache_read_per_1m=_decimal(row.cache_read_per_1m),
        cache_write_per_1m=_decimal(row.cache_write_per_1m),
        billing_mode=row.billing_mode or "usage",
        source=row.source or "manual",
    )


price_manager = PriceManager()
