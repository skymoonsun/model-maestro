"""Configuration management"""

import json
import logging
import os
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional, List, Any, Tuple
from pydantic_settings import BaseSettings
from functools import lru_cache

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings"""
    ollama_base_url: str = "http://localhost:11434"
    jwt_secret_key: str
    log_level: str = "INFO"
    database_url: str
    admin_token: str
    # The first admin account, created at startup when there is no admin yet.
    # No default password: without one no account is created and the panel is
    # entered with ADMIN_TOKEN. Changing it later does not change the stored
    # password.
    admin_username: str = "admin"
    admin_password: str = ""
    # How long a sign-in lasts.
    session_ttl_hours: float = 12.0
    redis_url: str = "redis://localhost:6379/0"
    docs_username: str = "admin"
    docs_password: str = "changeme"
    
    # Ollama Official Web Search API
    ollama_web_search_url: str = "https://ollama.com/api/web_search"
    ollama_api_key: Optional[str] = None

    # Google OAuth for Antigravity nodes
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    google_redirect_uri: str = "http://localhost:3000/admin/oauth/callback"

    # Key material for encrypting stored credentials (app/crypto.py).
    # Falls back to JWT_SECRET_KEY when unset.
    credential_encryption_key: Optional[str] = None

    # How long routing traces of flow groups are kept.
    routing_trace_retention_days: int = 14

    # Routing by what a request is about (content / semantic routers of a flow).
    # The request waits for the classifier, so the wait is bounded; without an
    # answer in time it is routed as "no category".
    content_router_timeout_sec: float = 8.0
    # Embedding model of a semantic router that names none itself.
    routing_embed_model: str = "nomic-embed-text"

    # Cost tracking (app/pricing.py). Prices can be read from a public catalog:
    # on demand (POST /admin/costs/prices/sync) or, when the interval is set,
    # on a schedule. 0 = the gateway never contacts the catalog by itself.
    price_catalog_url: str = "https://models.dev/api.json"
    price_catalog_sync_hours: int = 0

    # Tracing (app/services/request_trace.py): export every model request as
    # an OpenTelemetry trace to an OTLP/HTTP collector. Empty = off.
    otlp_endpoint: str = ""
    otlp_headers: str = ""  # "name=value,name2=value2", e.g. an API key the collector wants
    otlp_service_name: str = "model-maestro"
    # Prompts and answers are NOT exported unless this is switched on.
    tracing_capture_content: bool = False
    tracing_max_attr_chars: int = 8000
    # Link to a trace in your viewer, shown in Request Logs: "https://viewer/traces/{trace_id}"
    trace_url_template: str = ""

    class Config:
        env_file = ".env"
        case_sensitive = False


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings"""
    return Settings()


def filter_tools_for_model(model_name: str, tools: List[dict]) -> List[dict]:
    """
    Model için tanımlı allowed tools config varsa tools listesini filtreler.
    DB tabanlı ToolSet ve ModelConfig mekanizmasını kullanır.

    Args:
        model_name: İstekteki model adı
        tools: Orijinal tools listesi

    Returns:
        Filtrelenmiş tools listesi (kısıtlama yoksa orijinal döner)
    """
    if not tools:
        return tools
    from app.services import config_manager  # Lazy import to avoid circular dependency
    allowed_names = config_manager.get_model_allowed_tools(model_name)
    
    # None means all tools allowed
    if allowed_names is None:
        return tools

    allowed_set = set(allowed_names)
    filtered = []
    for t in tools:
        if t.get("type") == "function":
            name = t.get("function", {}).get("name")
            if name and name in allowed_set:
                filtered.append(t)
        else:
            filtered.append(t)  # Type not recognized, leave as is
    return filtered


def get_allowed_tools_for_model(model_name: str) -> Optional[List[str]]:
    """
    Model için reduced tools config var mı döner.
    None = tüm tool'lar kullanılır.
    DB üzerinden alınır.
    """
    if not model_name:
        return None
    from app.services import config_manager  # Lazy import to avoid circular dependency
    return config_manager.get_model_allowed_tools(model_name)


# =============================================================================
# CONTEXT LENGTH UTILITIES
# =============================================================================
# Ollama'nın varsayılan num_ctx değeri 4096 token - bu çoğu kullanım için
# yetersiz. Context uzunlukları artık DB'de model_mappings tablosunda saklanır
# ve /admin/model-mappings endpoint'i üzerinden yönetilir.
#
# Cursor bu bilgiyi kullanarak:
# 1. Context kullanım yüzdesini gösterir (ör. "40% - 80K/200K")
# 2. Auto-summarize tetikler (context %90'a ulaşınca)
# 3. Daha verimli context yönetimi yapar

# Varsayılan context uzunluğu (DB'de tanımlı olmayan modeller için)
DEFAULT_CONTEXT_LENGTH = 32768


def parse_context_length(value: str) -> int:
    """
    İnsan-dostu context length formatını token sayısına çevirir.
    
    Desteklenen formatlar:
    - "198K" veya "198k" -> 198 * 1024 = 202752
    - "1M" veya "1m" -> 1 * 1024 * 1024 = 1048576
    - "128K" -> 131072
    - "32768" -> 32768 (düz sayı)
    - "32.5K" -> 33280 (ondalıklı)
    """
    if not value:
        raise ValueError("Context length boş olamaz")
    
    value = value.strip().upper()
    
    if value.endswith('K'):
        num = float(value[:-1])
        return int(num * 1024)
    elif value.endswith('M'):
        num = float(value[:-1])
        return int(num * 1024 * 1024)
    else:
        # Düz sayı
        return int(value)


def format_context_length(tokens: int) -> str:
    """
    Token sayısını insan-dostu formata çevirir.
    
    Örnekler:
    - 202752 -> "198K"
    - 131072 -> "128K"
    - 1048576 -> "1M"
    - 32768 -> "32K"
    """
    if not tokens:
        return None
    
    if tokens >= 1024 * 1024 and tokens % (1024 * 1024) == 0:
        return f"{tokens // (1024 * 1024)}M"
    elif tokens >= 1024:
        k_val = tokens / 1024
        if k_val == int(k_val):
            return f"{int(k_val)}K"
        else:
            return f"{k_val:.1f}K"
    else:
        return str(tokens)


def get_context_length_for_model(model_name: str) -> int:
    """
    Model için yapılandırılmış context uzunluğunu döner.
    Önce DB'deki (cache'deki) tam eşleşmeye bakar,
    bulamazsa DEFAULT_CONTEXT_LENGTH döner.

    Args:
        model_name: Model adı (display name veya real name)

    Returns:
        Context uzunluğu (token cinsinden)
    """
    if not model_name:
        return DEFAULT_CONTEXT_LENGTH
    
    # ModelMappingManager'daki context_lengths cache'ine bak
    ctx = model_mapper.get_context_length(model_name)
    if ctx:
        return ctx
    
    return DEFAULT_CONTEXT_LENGTH


class ModelMappingManager:
    """
    Manage model name mappings

    Uses PostgreSQL for storage with JSON file cache for performance.

    A display name may have SEVERAL mappings: the same client-visible model
    can be called differently on different nodes. Each mapping is either
    global (applies on every node) or pinned to specific nodes. For one
    display name there is at most one global mapping and a node appears in at
    most one pinned mapping, so the real name for a node is never ambiguous.
    """

    def __init__(self, cache_dir: Optional[str] = None):
        # Auto-detect cache directory: /app/cache for Docker, ./cache for local
        if cache_dir is None:
            if os.path.exists("/app"):
                cache_dir = "/app/cache"
            else:
                # Local development
                cache_dir = os.path.join(os.getcwd(), "cache")

        self.cache_dir = cache_dir
        self.cache_file = os.path.join(cache_dir, "model_mappings.json")
        # display_name -> its mappings in creation order:
        #   [{"real_name": str, "node_ids": [int, ...]}, ...]   (empty node_ids = global)
        self._mappings: Dict[str, List[Dict[str, Any]]] = {}
        self._reverse_mappings: Dict[str, List[str]] = {}  # One real_name can have multiple display_names
        self._context_lengths: Dict[str, int] = {}  # display_name -> context_length (token)
        self._capabilities: Dict[str, List[str]] = {}  # display_name -> capabilities
        # What the nodes themselves report, keyed by the REAL model name. The
        # only source for a model that has no mapping (most of them).
        self._node_context_lengths: Dict[str, int] = {}
        self._node_capabilities: Dict[str, List[str]] = {}
        self._cache_loaded = False

        # Ensure cache directory exists
        os.makedirs(cache_dir, exist_ok=True)
        print(f"Using cache directory: {cache_dir}")

    def _index_rows(self, rows: Iterable[Mapping[str, Any]]) -> None:
        """Rebuild every in-memory lookup from mapping rows.

        Each row is ``{"display_name", "real_name", "node_ids", "context_length",
        "capabilities"}``, in creation order. When several rows share a display
        name, the first one that carries a context length (or capabilities)
        describes the display name.
        """
        mappings: Dict[str, List[Dict[str, Any]]] = {}
        reverse: Dict[str, List[str]] = {}
        context_lengths: Dict[str, int] = {}
        capabilities: Dict[str, List[str]] = {}
        for row in rows:
            display_name, real_name = row["display_name"], row["real_name"]
            mappings.setdefault(display_name, []).append({
                "real_name": real_name,
                "node_ids": sorted({int(n) for n in (row.get("node_ids") or [])}),
            })
            display_names = reverse.setdefault(real_name, [])
            if display_name not in display_names:
                display_names.append(display_name)
            if row.get("context_length") and display_name not in context_lengths:
                context_lengths[display_name] = row["context_length"]
            if row.get("capabilities") and display_name not in capabilities:
                capabilities[display_name] = list(row["capabilities"])
        self._mappings = mappings
        self._reverse_mappings = reverse
        self._context_lengths = context_lengths
        self._capabilities = capabilities

    def _index_node_metadata(self, rows: Iterable[Any]) -> None:
        """Rebuild the node-reported metadata from ``(model_name, context_length, capabilities)`` rows.

        Context length: the smallest value among the nodes that host the
        model (see ``lowest_context_by_name``). Capabilities: those of the
        first row that reports any.
        """
        from app.model_metadata import lowest_context_by_name

        rows = list(rows)
        capabilities: Dict[str, List[str]] = {}
        for name, _context_length, caps in rows:
            if name and caps and name not in capabilities:
                capabilities[name] = list(caps)
        self._node_context_lengths = lowest_context_by_name(rows)
        self._node_capabilities = capabilities

    def _node_metadata_for(self, model_name: str, store: Dict[str, Any]) -> Optional[Any]:
        """Node-reported value for a name: the name itself, then each real name it maps to."""
        if model_name in store:
            return store[model_name]
        for real_name in self.get_all_real_names(model_name):
            if real_name in store:
                return store[real_name]
        return None

    async def _load_node_metadata(self, session: Any) -> None:
        """Read what the nodes report about their models. A failure leaves the previous values."""
        try:
            from sqlalchemy import or_, select
            from app.models_db import NodeModel

            rows = (await session.execute(
                select(NodeModel.model_name, NodeModel.context_length, NodeModel.capabilities)
                .where(or_(NodeModel.context_length.isnot(None), NodeModel.capabilities.isnot(None)))
                .order_by(NodeModel.id)
            )).all()
        except Exception as e:  # noqa: BLE001 — missing metadata must not drop the mappings
            print(f"Error loading node model metadata: {e}")
            return
        self._index_node_metadata(rows)

    async def reload_node_metadata(self) -> None:
        """Refresh the node-reported metadata after a node sync changed it."""
        try:
            from app.database import async_session_maker

            async with async_session_maker() as session:
                await self._load_node_metadata(session)
        except Exception as e:  # noqa: BLE001
            print(f"Error reloading node model metadata: {e}")

    def _load_from_cache_file(self) -> bool:
        """Load model mappings from JSON cache file"""
        try:
            if not os.path.exists(self.cache_file):
                return False

            with open(self.cache_file, 'r', encoding='utf-8') as f:
                data = json.load(f)

            # A snapshot written before several mappings per display name
            # existed holds one real name per display name, with the node
            # restriction in a separate "mapping_node_ids" table.
            legacy_node_ids = data.get("mapping_node_ids", {}) or {}
            mappings: Dict[str, List[Dict[str, Any]]] = {}
            for display_name, value in (data.get("mappings", {}) or {}).items():
                if isinstance(value, str):
                    mappings[display_name] = [{
                        "real_name": value,
                        "node_ids": sorted({int(n) for n in legacy_node_ids.get(display_name, [])}),
                    }]
                elif isinstance(value, list):
                    mappings[display_name] = [
                        {
                            "real_name": entry["real_name"],
                            "node_ids": sorted({int(n) for n in (entry.get("node_ids") or [])}),
                        }
                        for entry in value
                        if isinstance(entry, dict) and entry.get("real_name")
                    ]

            # Handle both old format (string) and new format (list) for reverse_mappings
            reverse_mappings: Dict[str, List[str]] = {}
            for real_name, display_names in (data.get("reverse_mappings", {}) or {}).items():
                if isinstance(display_names, str):
                    reverse_mappings[real_name] = [display_names]
                elif isinstance(display_names, list):
                    reverse_mappings[real_name] = display_names

            self._mappings = mappings
            self._reverse_mappings = reverse_mappings
            self._context_lengths = data.get("context_lengths", {}) or {}
            self._capabilities = data.get("capabilities", {}) or {}
            self._cache_loaded = True
            print(f"Loaded {len(self._mappings)} model mappings from cache file")
            if self._context_lengths:
                print(f"Loaded {len(self._context_lengths)} context length configs from cache file")
            if self._capabilities:
                print(f"Loaded {len(self._capabilities)} capabilities configs from cache file")
            return True
        except Exception as e:
            print(f"Error loading model mappings from cache file: {e}")
            return False

    def _save_to_cache_file(self):
        """Save model mappings to JSON cache file"""
        try:
            data = {
                "mappings": self._mappings,
                "reverse_mappings": self._reverse_mappings,
                "context_lengths": self._context_lengths,
                "capabilities": self._capabilities,
            }

            # Write to temporary file first, then rename (atomic operation)
            temp_file = f"{self.cache_file}.tmp"
            with open(temp_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)

            # Atomic rename
            if os.path.exists(self.cache_file):
                os.remove(self.cache_file)
            os.rename(temp_file, self.cache_file)

            print(f"Saved {len(self._mappings)} model mappings to cache file")
        except Exception as e:
            print(f"Error saving model mappings to cache file: {e}")
            # Try to clean up temp file if it exists
            temp_file = f"{self.cache_file}.tmp"
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except:
                    pass

    @staticmethod
    def _row_dict(mapping: Any) -> Dict[str, Any]:
        """A ``ModelMapping`` row (nodes loaded) as plain data."""
        return {
            "display_name": mapping.display_name,
            "real_name": mapping.real_name,
            "node_ids": sorted({n.id for n in mapping.nodes}) if mapping.nodes else [],
            "context_length": mapping.context_length,
            "capabilities": mapping.capabilities,
            "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
        }

    async def _load_from_db(self):
        """Load model mappings from PostgreSQL.

        A failed load leaves the mappings that are already in memory in place:
        every write reloads from here, and a database hiccup right after one
        must not leave the gateway without any mapping at all.
        """
        try:
            from app.repositories.model_mapping_repository import ModelMappingRepository
            from app.database import async_session_maker

            async with async_session_maker() as session:
                repo = ModelMappingRepository(session)
                rows = [self._row_dict(m) for m in await repo.list_all()]
                await self._load_node_metadata(session)

            self._index_rows(rows)
            self._cache_loaded = True

            # Save to cache file
            self._save_to_cache_file()

            print(f"Loaded {len(self._mappings)} model mappings from database")
            if self._context_lengths:
                print(f"Loaded {len(self._context_lengths)} context length configs from database")

        except Exception as e:
            print(f"Error loading model mappings from DB: {e}")

    async def ensure_loaded(self):
        """
        Load model mappings once per process.

        PostgreSQL is the source of truth. The JSON file under cache_dir is a
        write-through snapshot (see _load_from_db);

        loading from file first caused stale mappings when DB was updated but the
        on-disk file still held an older snapshot (e.g. Docker volume).
        """
        if self._cache_loaded:
            return
        await self._load_from_db()
        if not self._cache_loaded:
            # DB unreachable or failed — last resort: snapshot from previous successful sync
            if self._load_from_cache_file():
                print(
                    "Model mappings: loaded from JSON cache file (database unavailable); "
                    "mappings may be stale until DB is reachable."
                )
            else:
                print("Model mappings: database load failed and no cache file; mappings empty")

    def get_restricted_node_ids(self, display_name: str) -> Optional[List[int]]:
        """
        The nodes this display name may be routed to, or None when any node will do.

        Every mapping pinned to nodes: the union of those nodes. As soon as one
        mapping is global the display name is valid on every node, so there is
        no restriction.
        """
        key = self._mapping_lookup_key(display_name)
        if key is None and display_name.endswith(":latest"):
            # A row stored without a tag also restricts the ``:latest`` spelling.
            bare = display_name[: -len(":latest")]
            if bare in self._mappings:
                key = bare
        if key is None:
            return None
        candidates = self._mappings[key]
        if any(not c["node_ids"] for c in candidates):
            return None
        ids = sorted({n for c in candidates for n in c["node_ids"]})
        return ids or None

    def _mapping_lookup_key(self, display_name: str) -> Optional[str]:
        """Internal key used in `_mappings` for this client-visible name."""
        if display_name in self._mappings:
            return display_name
        if ':' not in display_name:
            latest_name = f"{display_name}:latest"
            if latest_name in self._mappings:
                return latest_name
        return None

    def get_real_model_name_for_node(
        self, display_name: str, selected_node_id: Optional[int]
    ) -> str:
        """
        Map display -> real for the outbound node.

        1. The mapping pinned to ``selected_node_id`` wins.
        2. Otherwise the global mapping (no node restriction) applies.
        3. Otherwise — every mapping is pinned and none covers this node — the
           ``display_name`` is forwarded as it is, so catalogs that use the
           client-visible tag stay aligned.
        """
        key = self._mapping_lookup_key(display_name)
        if key is None:
            return display_name
        candidates = self._mappings[key]
        if selected_node_id is not None:
            for candidate in candidates:
                if selected_node_id in candidate["node_ids"]:
                    return candidate["real_name"]
        for candidate in candidates:
            if not candidate["node_ids"]:
                return candidate["real_name"]
        return display_name

    def get_real_model_name(self, display_name: str) -> str:
        """
        Convert display name to real Ollama model name
        (client -> ollama)

        Args:
            display_name: Model name from client (e.g., "gpt-oss:120b" or "glm-4.6")

        Returns:
            Real model name for Ollama (e.g., "gpt-oss:120b-cloud")

        Note:
            If display_name has no tag (no ':'), try with ':latest' suffix as well.
            Ollama automatically appends ':latest' to tagless model names.

            With several mappings for the display name this is its PRIMARY
            real name: the global mapping's, or the first one's when all are
            pinned to nodes. Use ``get_real_model_name_for_node`` once the
            node is known and ``get_all_real_names`` to find nodes.
        """
        key = self._mapping_lookup_key(display_name)
        if key is None:
            return display_name
        candidates = self._mappings[key]
        if not candidates:
            return display_name
        for candidate in candidates:
            if not candidate["node_ids"]:
                return candidate["real_name"]
        return candidates[0]["real_name"]

    def get_all_real_names(self, display_name: str) -> List[str]:
        """Every real name this display name maps to; ``[display_name]`` when it has no mapping.

        Node lookup must ask for all of them: with several mappings each node
        lists the model under a different real name.
        """
        key = self._mapping_lookup_key(display_name)
        if key is None or not self._mappings[key]:
            return [display_name]
        return list(dict.fromkeys(c["real_name"] for c in self._mappings[key]))

    def all_real_names(self) -> List[str]:
        """Every real name any display name maps to, each once."""
        return list(dict.fromkeys(
            c["real_name"] for candidates in self._mappings.values() for c in candidates
        ))

    def get_display_model_name(self, real_name: str) -> str:
        """
        Convert real Ollama model name to display name
        (ollama -> client)

        If multiple display names map to the same real name, returns the first one.

        Args:
            real_name: Model name from Ollama (e.g., "gpt-oss:120b-cloud")

        Returns:
            Display model name for client (e.g., "gpt-oss:120b")
        """
        display_names = self._reverse_mappings.get(real_name, [])
        if display_names:
            return display_names[0]  # Return first display name
        return real_name  # No mapping found, return as-is

    def get_all_display_names_for_real_name(self, real_name: str) -> List[str]:
        """
        Get all display names that map to a given real name

        Args:
            real_name: Real Ollama model name (e.g., "qwen2.5-coder:latest")

        Returns:
            List of display names (e.g., ["qwen3-coder:480b", "qwen3-coder:780b"])
            If no mappings exist, returns [real_name]
        """
        display_names = self._reverse_mappings.get(real_name, [])
        if display_names:
            return display_names
        return [real_name]  # No mapping found, return real_name as single item

    def get_all_mappings(self) -> Dict[str, str]:
        """All display names with their primary real name (see ``get_real_model_name``)."""
        return {display_name: self.get_real_model_name(display_name) for display_name in self._mappings}

    def get_context_length(self, model_name: str) -> Optional[int]:
        """
        Model için context uzunluğunu döner.

        Sıra, en özgülden en genele: mapping (display adıyla, sonra real ad
        üzerinden) -> node'un bildirdiği değer -> bilinen model ailesi.
        Admin mapping'e elle bir değer yazdıysa sağlayıcının söylediğini ezer;
        ölçülmüş değer de aile tablosunu ezer.

        Args:
            model_name: Model adı (display name veya real name)

        Returns:
            Context uzunluğu (token cinsinden) veya None
        """
        # Direkt display_name ile ara
        if model_name in self._context_lengths:
            return self._context_lengths[model_name]

        # real_name ile ara (reverse mapping ile display_name bul)
        display_names = self._reverse_mappings.get(model_name, [])
        for dn in display_names:
            if dn in self._context_lengths:
                return self._context_lengths[dn]

        # No value on a mapping: what the node reports for the model.
        measured = self._node_metadata_for(model_name, self._node_context_lengths)
        if measured:
            return measured

        # Nothing measured: the documented window of a well-known family.
        from app.model_metadata import known_context_length
        for name in dict.fromkeys([model_name, *self.get_all_real_names(model_name)]):
            known = known_context_length(name)
            if known:
                return known
        return None

    def get_capabilities(self, model_name: str) -> Optional[List[str]]:
        """
        Model için capabilities listesini döner ("completion", "tools", vb.).
        Önce display_name ile, sonra real_name ile arar.
        """
        # Direkt display_name ile ara
        if model_name in self._capabilities:
            return self._capabilities[model_name]

        # real_name ile ara (reverse mapping ile display_name bul)
        display_names = self._reverse_mappings.get(model_name, [])
        for dn in display_names:
            if dn in self._capabilities:
                return self._capabilities[dn]

        # No value on a mapping: what the node reports for the model.
        return self._node_metadata_for(model_name, self._node_capabilities)

    def get_all_context_lengths(self) -> Dict[str, int]:
        """Get all context lengths"""
        return self._context_lengths.copy()

    async def reload(self):
        """Reload mappings from database"""
        self._cache_loaded = False
        await self._load_from_db()

    async def invalidate_cache(self):
        """Invalidate cache (force reload from DB)"""
        self._cache_loaded = False

    @staticmethod
    def _raise_on_conflict(display_name: str, siblings: Iterable[Any], node_ids: Iterable[int]) -> None:
        """Refuse a mapping that would make the real name for some node ambiguous.

        ``siblings`` are the OTHER mapping rows of the same display name. Two
        global mappings, or two mappings pinned to the same node, would both
        claim that node — and which real name it gets would depend on row order.
        """
        wanted = {int(n) for n in (node_ids or [])}
        for other in siblings:
            other_nodes = {n.id for n in (other.nodes or [])}
            if not wanted and not other_nodes:
                raise ValueError(
                    f"'{display_name}' already has a mapping for all nodes (-> {other.real_name}). "
                    "Pin one of the two mappings to specific nodes."
                )
            overlap = sorted(wanted & other_nodes)
            if overlap:
                raise ValueError(
                    f"'{display_name}' is already mapped to {other.real_name} on node(s) {overlap}."
                )

    async def create_or_update_mapping(
        self,
        display_name: str,
        real_name: str,
        context_length: Optional[int] = None,
        capabilities: Optional[List[str]] = None,
        node_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Create or update a model mapping in database (upsert).

        A mapping is identified by ``display_name`` + ``real_name``: the same
        pair updates the existing row, a new real name ADDS another mapping
        for the display name.

        Raises:
            ValueError: the mapping would overlap another mapping of the same
                display name (see ``_raise_on_conflict``), or names an unknown node.
        """
        from app.repositories.model_mapping_repository import ModelMappingRepository
        from app.database import async_session_maker

        async with async_session_maker() as session:
            repo = ModelMappingRepository(session)
            rows = await repo.list_by_display_name(display_name)
            existing = next((m for m in rows if m.real_name == real_name), None)
            if node_ids is not None:
                effective_node_ids = sorted({int(n) for n in node_ids})
            else:
                effective_node_ids = sorted({n.id for n in existing.nodes}) if existing else []
            self._raise_on_conflict(
                display_name, [m for m in rows if m is not existing], effective_node_ids
            )

            mapping, is_new = await repo.upsert(display_name, real_name, node_ids, context_length, capabilities)
            response = {
                "display_name": mapping.display_name,
                "real_name": mapping.real_name,
                "node_ids": effective_node_ids,
                "context_length": mapping.context_length,
                "capabilities": mapping.capabilities,
                "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
                "is_new": is_new,
            }

        await self._load_from_db()
        action = "Created" if is_new else "Updated"
        print(f"{action} mapping: {display_name} -> {real_name} (nodes={effective_node_ids or 'all'})")
        return response

    async def delete_mapping(self, display_name: str, real_name: Optional[str] = None):
        """Delete one mapping of a display name, or all of them when ``real_name`` is not given.

        Raises:
            ValueError: no such mapping.
        """
        from app.repositories.model_mapping_repository import ModelMappingRepository
        from app.database import async_session_maker

        async with async_session_maker() as session:
            repo = ModelMappingRepository(session)

            mapping = await repo.get_by_display_name(display_name, real_name)
            if not mapping:
                target = f"{display_name} -> {real_name}" if real_name else display_name
                raise ValueError(f"Model mapping not found: {target}")

            await repo.delete(display_name, real_name)
            await session.commit()

        await self._load_from_db()
        print(f"Deleted mapping: {display_name} -> {real_name or '(all)'}")

    async def update_mapping(
        self,
        old_display_name: str,
        new_display_name: Optional[str] = None,
        real_name: Optional[str] = None,
        context_length: Optional[int] = None,
        capabilities: Optional[List[str]] = None,
        node_ids: Optional[List[int]] = None,
        old_real_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Mevcut bir mapping'i güncelle. display_name de dahil tüm alanlar değiştirilebilir.

        The row is identified by ``old_display_name`` + ``old_real_name``. When
        ``old_real_name`` is not given: the row whose real name equals
        ``real_name`` if there is one, else the display name's only mapping.

        Raises:
            ValueError: no such mapping, the display name has several mappings
                and none was singled out, the new name pair already exists, or
                the change would overlap another mapping of the display name.
        """
        from app.repositories.model_mapping_repository import ModelMappingRepository
        from app.database import async_session_maker

        async with async_session_maker() as session:
            repo = ModelMappingRepository(session)
            rows = await repo.list_by_display_name(old_display_name)
            if not rows:
                raise ValueError(f"Model mapping not found: {old_display_name}")

            if old_real_name is not None:
                mapping = next((m for m in rows if m.real_name == old_real_name), None)
                if mapping is None:
                    raise ValueError(f"Model mapping not found: {old_display_name} -> {old_real_name}")
            else:
                mapping = next((m for m in rows if m.real_name == real_name), None)
                if mapping is None:
                    if len(rows) > 1:
                        raise ValueError(
                            f"'{old_display_name}' has {len(rows)} mappings; "
                            "name the one to change with old_real_name."
                        )
                    mapping = rows[0]

            target_display = new_display_name or old_display_name
            target_real = real_name if real_name is not None else mapping.real_name
            siblings = [
                m for m in await repo.list_by_display_name(target_display) if m.id != mapping.id
            ]
            if any(m.real_name == target_real for m in siblings):
                raise ValueError(f"Mapping already exists: {target_display} -> {target_real}")
            if node_ids is not None:
                effective_node_ids = sorted({int(n) for n in node_ids})
            else:
                effective_node_ids = sorted({n.id for n in mapping.nodes})
            self._raise_on_conflict(target_display, siblings, effective_node_ids)

            mapping.display_name = target_display
            mapping.real_name = target_real
            if context_length is not None:
                mapping.context_length = context_length
            if capabilities is not None:
                mapping.capabilities = capabilities
            if node_ids is not None:
                await repo.sync_mapping_nodes(mapping, node_ids)

            await session.commit()
            await session.refresh(mapping)

            response = {
                "display_name": mapping.display_name,
                "real_name": mapping.real_name,
                "node_ids": effective_node_ids,
                "context_length": mapping.context_length,
                "capabilities": mapping.capabilities,
                "created_at": mapping.created_at.isoformat() if mapping.created_at else None,
            }

        await self._load_from_db()
        print(f"Updated mapping: {old_display_name} -> {response['display_name']} ({response['real_name']})")
        return response

    async def list_mappings(self):
        """List all model mappings from database"""
        from app.repositories.model_mapping_repository import ModelMappingRepository
        from app.database import async_session_maker

        async with async_session_maker() as session:
            repo = ModelMappingRepository(session)
            return [self._row_dict(m) for m in await repo.list_all()]


# A group member may itself be a group; resolution recurses into the child
# group. The bound keeps a cycle that slipped past the add-time guard from
# recursing forever.
_MAX_GROUP_NESTING_DEPTH = 8


class ModelGroupManager:
    """
    Manage model groups for dynamic model selection with fallback chains.

    Model groups allow routing requests to different models based on:
    - Capabilities (vision support, code generation, etc.)
    - Strategy (round_robin, weighted, priority)
    - Fallback chains (if one model fails, try the next)

    Groups are stored in DB and cached in memory for fast lookups.
    """

    def __init__(self):
        # Cache: group_name -> {group: ModelGroup, members: List[ModelGroupMember]}
        self._groups: Dict[str, Dict[str, Any]] = {}
        # Cache: group_name -> round_robin_index
        self._round_robin_indices: Dict[str, int] = {}
        # Cache: member_id -> {node_id: priority} (per-member node priority override)
        self._member_node_prio: Dict[int, Dict[int, int]] = {}
        # Track loaded state
        self._cache_loaded = False

    async def ensure_loaded(self):
        """Load groups from database (once on startup or after cache invalidation)"""
        if self._cache_loaded:
            return

        try:
            from app.repositories.model_group_repository import ModelGroupRepository
            from app.database import async_session_maker
            from app.models_db import model_group_member_nodes
            from sqlalchemy import select as _select

            async with async_session_maker() as session:
                repo = ModelGroupRepository(session)
                groups = await repo.get_all_groups(active_only=True)

                self._groups = {}
                all_member_ids: List[int] = []
                for group in groups:
                    members = await repo.get_members_by_group_name(group.name)
                    active_members = [m for m in members if m.is_active]
                    routing = self._routing_settings(group)
                    self._groups[group.name] = {
                        "group": group,
                        "members": active_members,
                        "routing": routing,
                        "flow": self._parse_flow(group, members, routing),
                    }
                    all_member_ids.extend(m.id for m in active_members)

                # Cache per-(member, node) priorities so routing can override the global
                # node priority for a member without lazy-loading the association.
                self._member_node_prio = {}
                if all_member_ids:
                    rows = await session.execute(
                        _select(
                            model_group_member_nodes.c.member_id,
                            model_group_member_nodes.c.node_id,
                            model_group_member_nodes.c.priority,
                        ).where(model_group_member_nodes.c.member_id.in_(all_member_ids))
                    )
                    for mid, nid, prio in rows.all():
                        self._member_node_prio.setdefault(mid, {})[int(nid)] = int(prio or 0)

                self._cache_loaded = True
                print(f"[ModelGroupManager] Loaded {len(self._groups)} model groups from database")

        except Exception as e:
            print(f"[ModelGroupManager] Error loading groups from DB: {e}")
            self._groups = {}
            self._member_node_prio = {}

    @staticmethod
    def _routing_settings(group: Any) -> Dict[str, Any]:
        """What the content / semantic routers of the group's flow work with."""
        from app.content_routing import validate_categories

        categories, _ = validate_categories(getattr(group, "content_categories", None))
        model = getattr(group, "router_model", None)
        return {
            "categories": categories,
            "router_model": model.strip() if isinstance(model, str) and model.strip() else None,
        }

    @staticmethod
    def _parse_flow(group: Any, members: List[Any], routing: Optional[Dict[str, Any]] = None) -> Optional[Any]:
        """The group's flow, ready to be walked — only when the group uses the flow strategy.

        A stored flow that no longer validates (it should not happen: flows
        are checked when saved) yields None, and the group is then resolved
        like a priority group instead of failing every request.
        """
        if getattr(group, "strategy", None) != "flow":
            return None
        raw = getattr(group, "flow_config", None)
        if not isinstance(raw, dict):
            return None
        try:
            from app.content_routing import category_names
            from app.flow_schema import validate_flow_config

            routing = routing or {}
            return validate_flow_config(
                raw, {m.id for m in members},
                category_names=category_names(routing.get("categories")),
                has_router_model=bool(routing.get("router_model")),
            )
        except Exception as e:  # noqa: BLE001
            print(f"[ModelGroupManager] Flow of group '{getattr(group, 'name', '?')}' is not usable: {e}")
            return None

    def is_group(self, model_name: str) -> bool:
        """Check if a model name is a group"""
        return model_name in self._groups

    def get_strategy(self, group_name: Optional[str]) -> Optional[str]:
        """The strategy of a group, or None when there is no such group."""
        entry = self._groups.get(group_name) if group_name else None
        return getattr(entry["group"], "strategy", None) if entry else None

    def get_auto_limits(self, group_name: Optional[str]) -> Optional[Dict[str, Optional[int]]]:
        """The limits of a group on the auto strategy, or None for anything else.

        Reads what is loaded; it does not load. A request reaches this after
        its group was resolved, which loads the groups.
        """
        entry = self._groups.get(group_name) if group_name else None
        if not entry or getattr(entry["group"], "strategy", None) != "auto":
            return None
        group = entry["group"]

        def positive(value: Any) -> Optional[int]:
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

        return {
            "max_input_tokens": positive(getattr(group, "auto_max_input_tokens", None)),
            "daily_request_cap": positive(getattr(group, "auto_daily_request_cap", None)),
        }

    def get_cache_settings(self, group_name: Optional[str]) -> Tuple[bool, str]:
        """``(cached?, scope)`` of a group for the response cache; ``(False, "isolated")`` when unknown."""
        entry = self._groups.get(group_name) if group_name else None
        if not entry:
            return False, "isolated"
        group = entry["group"]
        scope = getattr(group, "cache_scope", None)
        return getattr(group, "cache_enabled", None) is True, scope if scope == "global" else "isolated"

    def routing_settings(self, group_name: Optional[str]) -> Optional[Dict[str, Any]]:
        """The categories and classifier model of a group, or None when there is no such group.

        ``{"categories": [{"name", "description"}], "router_model": name or None}``
        """
        entry = self._groups.get(group_name) if group_name else None
        if not entry:
            return None
        return entry.get("routing") or {"categories": [], "router_model": None}

    def get_flow(self, group_name: Optional[str]) -> Optional[Any]:
        """The validated flow of a group that uses the flow strategy, else None."""
        entry = self._groups.get(group_name) if group_name else None
        return entry.get("flow") if entry else None

    def member_by_id(self, group_name: Optional[str], member_id: Optional[int]) -> Optional[Any]:
        """An ACTIVE member of a group by its id, or None."""
        entry = self._groups.get(group_name) if group_name else None
        if not entry or member_id is None:
            return None
        return next((m for m in entry["members"] if m.id == member_id), None)

    def _detect_vision_request(self, messages: List[Dict[str, Any]]) -> bool:
        """
        Detect if request contains images (vision capability needed).

        Checks for:
        - image_url content in messages
        - base64 encoded images in content

        Args:
            messages: List of chat messages

        Returns:
            True if vision capability is needed
        """
        if not messages:
            return False

        for message in messages:
            content = message.get("content")
            if not content:
                continue

            # Handle string content (might contain base64 image)
            if isinstance(content, str):
                # Check for base64 image data URL pattern
                if "data:image/" in content:
                    return True
                continue

            # Handle list content (OpenAI format with image_url)
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue

                    # Check for image_url type
                    if part.get("type") == "image_url":
                        return True

                    # Check for image base64 in text
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        if "data:image/" in part.get("text", ""):
                            return True

                    # Check for image field
                    if "image" in part:
                        return True

        return False

    def _select_by_capability(
        self, members: List[Any], needs_vision: bool
    ) -> Optional[Any]:
        """
        Select a member only when vision is required.

        Non-vision requests use ``_select_by_strategy`` so priority / round_robin /
        weighted behave as configured.
        """
        if not members or not needs_vision:
            return None

        # Members the admin marked as THE vision models of this group come first.
        vision_sources = [m for m in members if getattr(m, "is_vision_source", False) is True]
        if vision_sources:
            return min(vision_sources, key=lambda m: m.priority)

        vision_members = [
            m
            for m in members
            if m.capability_tags and "vision" in m.capability_tags
        ]
        if vision_members:
            return min(vision_members, key=lambda m: m.priority)

        logger.warning(
            "[ModelGroupManager] Vision-capable content detected but no active member "
            "has capability_tags including 'vision'; falling back to group strategy selection."
        )
        return None

    def _select_by_strategy(
        self, members: List[Any], strategy: str, group_name: str
    ) -> Optional[Any]:
        """
        Select a member based on the group's strategy.

        Strategies:
        - round_robin: Cycle through members in order
        - weighted: Random selection based on weights
        - priority: Always select highest priority (lowest number)

        Args:
            members: List of ModelGroupMember objects
            strategy: Selection strategy
            group_name: Group name (for round_robin state tracking)

        Returns:
            Selected ModelGroupMember or None
        """
        if not members:
            return None

        if strategy == "priority":
            # Always select lowest priority number
            return min(members, key=lambda m: m.priority)

        elif strategy == "weighted":
            # Weighted random selection
            import random

            total_weight = sum(m.weight for m in members)
            if total_weight == 0:
                return members[0]

            r = random.uniform(0, total_weight)
            cumulative = 0
            for member in members:
                cumulative += member.weight
                if r <= cumulative:
                    return member
            return members[-1]

        else:  # round_robin (default)
            # Cycle through members
            current_index = self._round_robin_indices.get(group_name, 0)
            sorted_members = sorted(members, key=lambda m: m.priority)
            selected = sorted_members[current_index % len(sorted_members)]
            self._round_robin_indices[group_name] = current_index + 1
            return selected

    async def resolve_model_with_metadata(
        self,
        model_name: str,
        request_data: Optional[Dict[str, Any]] = None,
        _seen: Optional[set] = None,
    ) -> Tuple[str, Optional[List[int]], Optional[Dict[int, int]]]:
        """
        Resolve a group slug to a member ``model_display_name`` and that member's preferred nodes.

        **Member selection** follows ``group.strategy``:

        - ``priority``: always the active member with the lowest ``priority`` number.
        - ``round_robin``: cycles through members ordered by ``priority``.
        - ``weighted``: weighted random choice among active members.

        If the request needs vision (images), a vision-tagged member is chosen first
        (among those, lowest ``priority``); if none qualify, falls back to strategy as above.

        **Load balancing**: regardless of strategy, ``preferred_node_ids`` are only those
        nodes linked to the **selected** member—not a union across all group members.

        **Group-in-group**: if the selected member's ``model_display_name`` is itself a
        group, resolution continues inside that child group (its own strategy, its own
        members' preferred nodes). ``_seen`` and ``_MAX_GROUP_NESTING_DEPTH`` guard
        against cycles; a group that cannot be resolved further is returned as its slug.

        Non-group ``model_name`` is returned unchanged with no preferred nodes.

        Returns:
            Tuple of (actual_model_name, preferred_node_ids, node_priority_overrides)
        """
        await self.ensure_loaded()

        # Not a group - return as-is (backward compatible)
        if model_name not in self._groups:
            return model_name, None, None

        # Cycle / depth guard for nested groups.
        if _seen is None:
            _seen = set()
        if model_name in _seen or len(_seen) >= _MAX_GROUP_NESTING_DEPTH:
            logger.warning(
                f"[ModelGroupManager] Group '{model_name}' nesting cycle or depth "
                f"limit hit (seen={sorted(_seen)}); resolving to slug unchanged"
            )
            return model_name, None, None
        _seen = _seen | {model_name}

        group_data = self._groups[model_name]
        group = group_data["group"]
        members = group_data["members"]

        if not members:
            logger.warning(f"[ModelGroupManager] Group '{model_name}' has no active members")
            return model_name, None, None

        # A group on the flow strategy is resolved by walking its flow. The
        # graph is explicit about everything, vision included (a rule can test
        # has_vision), so none of the selection below applies. A flow that
        # leads to no usable member falls back to the group's priority order
        # rather than failing the request.
        flow = group_data.get("flow")
        if flow is not None:
            from app import flow_routing

            flow_member = await flow_routing.pick_initial(model_name, flow, request_data, self)
            if flow_member is None:
                flow_member = self._select_by_strategy(members, "priority", model_name)
            if flow_member is not None:
                return await self._resolve_selected(flow_member, request_data, _seen)
            return model_name, None, None

        # A group on the auto strategy asks its rules first. When none decides,
        # the group is resolved by priority; the trace says which it was.
        strategy = group.strategy
        if strategy == "auto":
            from app import auto_model, routing_trace

            rules = getattr(group, "auto_rules", None)
            decided = auto_model.evaluate_auto_rules(
                rules if isinstance(rules, list) else None,
                [m.model_display_name for m in members], request_data,
            )
            auth = (request_data or {}).get("_auth")
            routing_trace.begin(model_name, "auto", auth.get("username") if isinstance(auth, dict) else None, {
                "input_tokens": auto_model.estimate_input_tokens(request_data),
                "has_vision": auto_model.has_vision(request_data),
                "username": auth.get("username") if isinstance(auth, dict) else None,
            })
            auto_member = None
            if decided is not None:
                auto_member = next((m for m in members if m.model_display_name == decided[1]), None)
            if auto_member is None:
                decided = None
                auto_member = self._select_by_strategy(members, "priority", model_name)
            if auto_member is not None:
                routing_trace.add(
                    "pick", rule=rules[decided[0]] if decided is not None else None,
                    model=auto_member.model_display_name,
                )
                return await self._resolve_selected(auto_member, request_data, _seen)
            return model_name, None, None

        # Detect if vision capability is needed
        needs_vision = False
        if request_data:
            messages = request_data.get("messages", [])
            needs_vision = self._detect_vision_request(messages)

        # Vision: narrow to vision-capable members (then lowest priority among them).
        # Otherwise member choice is entirely driven by group.strategy (priority / round_robin / weighted).
        selected = self._select_by_capability(members, needs_vision)

        if not selected:
            selected = self._select_by_strategy(members, group.strategy, model_name)

        if selected:
            resolved, pids, overrides = await self._resolve_selected(selected, request_data, _seen)
            logger.info(
                f"[ModelGroupManager] Group '{model_name}' -> '{resolved}' "
                f"(strategy={group.strategy}, vision={needs_vision}, "
                f"preferred_node_ids={pids}, node_priority_overrides={overrides})"
            )
            return resolved, pids, overrides

        # Fallback: return group name (will be handled by model_mapper)
        return model_name, None, None

    async def _resolve_selected(
        self,
        selected: Any,
        request_data: Optional[Dict[str, Any]],
        _seen: set,
    ) -> Tuple[str, Optional[List[int]], Optional[Dict[int, int]]]:
        """Turn a selected member into a concrete (model, preferred nodes, overrides).

        A member that is itself a group is resolved through that child group.
        The parent link's own preferred nodes are deliberately ignored then: a
        group member routes through the child group, not through nodes
        attached to the link.
        """
        name = selected.model_display_name
        if name in self._groups:
            return await self.resolve_model_with_metadata(name, request_data, _seen)
        return (
            name,
            self.preferred_node_ids_for_member(selected),
            self.node_priority_overrides_for_member(selected),
        )

    async def group_contains_transitively(self, start_group: str, target: str) -> bool:
        """True if ``target`` is reachable as a (possibly nested) member of ``start_group``."""
        await self.ensure_loaded()
        stack = [start_group]
        seen: set = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            data = self._groups.get(current)
            if not data:
                continue
            for member in data["members"]:
                child = getattr(member, "model_display_name", None)
                if child == target:
                    return True
                if child in self._groups:
                    stack.append(child)
        return False

    async def would_create_cycle(self, parent_group: str, child_member: str) -> bool:
        """True if adding ``child_member`` to ``parent_group`` would form a cycle.

        A plain model can never create one. A group does, either by being the
        parent itself or by already (transitively) containing the parent.
        """
        await self.ensure_loaded()
        if child_member == parent_group:
            return True
        if child_member not in self._groups:
            return False
        return await self.group_contains_transitively(child_member, parent_group)

    async def resolve_model(
        self, model_name: str, request_data: Optional[Dict[str, Any]] = None
    ) -> str:
        """
        Resolve a model name to an actual model name.

        Backward-compatible wrapper around resolve_model_with_metadata().

        Args:
            model_name: Model name from client request
            request_data: Optional request body (for capability detection)

        Returns:
            Actual model name to use (display_name from member)
        """
        resolved, _, _ = await self.resolve_model_with_metadata(model_name, request_data)
        return resolved

    def get_fallback(
        self, group_name: str, failed_model: str, tried_models: Optional[set] = None,
        needs_vision: bool = False,
    ) -> Optional[str]:
        """
        Get the next model from a group by priority order after a failure.

        Iterates through all active members in priority order (lowest number first),
        skipping any model already in tried_models.

        When ``needs_vision`` is set (the request carries images), members are
        tried in three passes: ``is_vision_source`` members, then members
        tagged "vision", then anyone left — a vision request is never
        dead-ended just because no vision member remains.

        Args:
            group_name: Name of the group
            failed_model: The model that failed
            tried_models: Set of model names already tried (including the failed one)
            needs_vision: Whether the request requires a vision-capable model

        Returns:
            Next model name or None if all members exhausted
        """
        if group_name not in self._groups:
            return None

        group_data = self._groups[group_name]
        members = group_data["members"]

        # Build the set of models to skip
        skip = set()
        if tried_models:
            skip = set(tried_models)
        skip.add(failed_model)

        # Try members in priority order, skipping already-tried models
        sorted_members = sorted(members, key=lambda m: m.priority)

        if needs_vision:
            for member in sorted_members:
                if member.model_display_name not in skip and getattr(member, "is_vision_source", False) is True:
                    return member.model_display_name
            for member in sorted_members:
                if member.model_display_name not in skip and (
                    member.capability_tags and "vision" in member.capability_tags
                ):
                    return member.model_display_name

        for member in sorted_members:
            if member.model_display_name not in skip:
                return member.model_display_name

        return None

    def get_fallback_413(self, group_name: str, failed_model: str) -> Optional[str]:
        """Return the 413 fallback model for a group (any member flagged is_fallback_413)."""
        if group_name not in self._groups:
            return None
        skip = {failed_model}
        sorted_members = sorted(self._groups[group_name]["members"], key=lambda m: m.priority)
        for member in sorted_members:
            if member.model_display_name not in skip and getattr(member, "is_fallback_413", False):
                return member.model_display_name
        return None

    def preferred_node_ids_for_member(self, member: Any) -> Optional[List[int]]:
        """
        Preferred node ids for one group member (LB runs only within this pool).

        Ordered by per-member priority (highest first) when priorities are set;
        otherwise insertion/relationship order. De-duplicated, order preserved.
        """
        pref = getattr(member, "preferred_nodes", None) or []
        ids: List[int] = []
        seen: set = set()
        for node in pref:
            nid = getattr(node, "id", None)
            if nid is None:
                continue
            nid = int(nid)
            if nid not in seen:
                seen.add(nid)
                ids.append(nid)
        # `preferred_nodes` is ordered by priority desc at the relationship level, but
        # fall back to the cached priority map in case the relationship wasn't ordered.
        prio = self._member_node_prio.get(getattr(member, "id", None) or -1)
        if prio and any(prio.get(n, 0) for n in ids):
            ids.sort(key=lambda n: prio.get(n, 0), reverse=True)
        return ids if ids else None

    def node_priority_overrides_for_member(self, member: Any) -> Optional[Dict[int, int]]:
        """
        Per-member node priority override map (node_id -> priority, higher = preferred).

        Returns None when the member has no explicit priorities (all 0) so routing
        falls back to the node's own global priority — preserving legacy behavior.
        """
        prio = self._member_node_prio.get(getattr(member, "id", None) or -1)
        if not prio:
            return None
        active = {nid: p for nid, p in prio.items() if p}
        return active or None

    def get_max_failover_retries(self, group_name: Optional[str], default: int) -> int:
        """
        Per-group override for proxy.py's failover loop bound (DEFAULT_MAX_FAILOVER_RETRIES).

        Falls back to ``default`` when there's no group (e.g. a plain mapping/model
        request), the group is unknown, or the group's ``max_failover_retries`` is
        unset/non-positive (NULL/<=0 means "use the global default").
        """
        if not group_name:
            return default
        info = self._groups.get(group_name)
        if not info:
            return default
        value = getattr(info["group"], "max_failover_retries", None)
        if not value or value <= 0:
            return default
        return value

    def get_member_by_display_name(self, group_name: str, display_name: str) -> Optional[Any]:
        """
        Find a group's member ORM object by its ``model_display_name``.

        Used after picking a fallback model (see ``get_fallback``/``get_fallback_413``,
        which return only the display-name string) to fetch that specific member's own
        ``preferred_node_ids``/``node_priority_overrides`` — the same per-member routing
        hints ``resolve_model_with_metadata`` applies for the initially-selected member.
        """
        info = self._groups.get(group_name)
        if not info:
            return None
        for m in info["members"]:
            if getattr(m, "model_display_name", None) == display_name:
                return m
        return None

    # ── Fail cache ──────────────────────────────────────────────────────────
    # Opt-in per group. A node that fails a group member with a retryable
    # error is remembered in Redis for ``fail_cache_ttl`` seconds; meanwhile
    # the proxy leaves it out for that member instead of retrying it on every
    # request. Entries are per (group, member, node): model-a failing on a
    # node does not take that node away from model-b of the same group.

    def is_fail_cache_enabled(self, group_name: Optional[str]) -> bool:
        """Has this group opted in to the fail cache?"""
        if not group_name:
            return False
        info = self._groups.get(group_name)
        if not info:
            return False
        return bool(getattr(info["group"], "fail_cache_enabled", False))

    def get_fail_cache_ttl(self, group_name: Optional[str]) -> int:
        """Cooldown in seconds for this group's fail cache (default 600)."""
        if not group_name:
            return 600
        info = self._groups.get(group_name)
        if not info:
            return 600
        return getattr(info["group"], "fail_cache_ttl", 600) or 600

    @staticmethod
    def _fail_cache_key(group_name: str, member_name: str, base_url: str) -> str:
        import hashlib
        url_hash = hashlib.md5(base_url.encode()).hexdigest()[:12]
        member_hash = hashlib.md5(member_name.encode()).hexdigest()[:8]
        return f"fail_cache:{group_name}:{member_hash}:{url_hash}"

    async def mark_node_failed(
        self,
        group_name: str,
        base_url: str,
        ttl: Optional[int] = None,
        member_name: Optional[str] = None,
    ) -> None:
        """Remember that ``base_url`` just failed ``member_name`` of this group. Never raises."""
        if not group_name or not base_url:
            return
        if not member_name:
            member_name = "_any_"
        if ttl is None:
            ttl = self.get_fail_cache_ttl(group_name)
        try:
            from app.redis import redis_manager
            if redis_manager and redis_manager.redis_client:
                key = self._fail_cache_key(group_name, member_name, base_url)
                await redis_manager.redis_client.setex(key, ttl, base_url)
                logger.info(
                    f"[FailCache] Marked node {base_url} as failed for group "
                    f"'{group_name}' member '{member_name}' (TTL={ttl}s)"
                )
        except Exception as e:
            logger.warning(f"[FailCache] Failed to mark node: {e}")

    async def get_failed_nodes(self, group_name: str, member_name: Optional[str] = None) -> set:
        """Base URLs currently cooling down for a group member (all members when none is given). Never raises."""
        if not group_name:
            return set()
        try:
            from app.redis import redis_manager
            if not redis_manager or not redis_manager.redis_client:
                return set()
            if member_name:
                import hashlib
                member_hash = hashlib.md5(member_name.encode()).hexdigest()[:8]
                pattern = f"fail_cache:{group_name}:{member_hash}:*"
            else:
                pattern = f"fail_cache:{group_name}:*"
            failed = set()
            async for key in redis_manager.redis_client.scan_iter(match=pattern, count=100):
                val = await redis_manager.redis_client.get(key)
                if val:
                    failed.add(val if isinstance(val, str) else val.decode())
            return failed
        except Exception as e:
            logger.warning(f"[FailCache] Failed to get failed nodes: {e}")
            return set()

    def get_member_catalog_names(self, group_name: str) -> List[str]:
        """Member ``model_display_name`` values used to match node catalogs during LB."""
        info = self._groups.get(group_name)
        if not info:
            return []
        out: List[str] = []
        for m in info["members"]:
            name = getattr(m, "model_display_name", None)
            if name and name not in out:
                out.append(str(name))
        return out

    def get_group_info(self, group_name: str) -> Optional[Dict[str, Any]]:
        """Get cached group info (group + members)"""
        return self._groups.get(group_name)

    def invalidate_cache(self, group_name: Optional[str] = None):
        """
        Invalidate cache for a specific group or all groups.

        Args:
            group_name: Specific group to invalidate, or None for all
        """
        if group_name:
            self._groups.pop(group_name, None)
            self._round_robin_indices.pop(group_name, None)
        else:
            self._groups.clear()
            self._round_robin_indices.clear()

        self._cache_loaded = False

    async def reload(self):
        """Force reload all groups from database"""
        self.invalidate_cache()
        await self.ensure_loaded()


# Global model mapping manager instance
model_mapper = ModelMappingManager()

# Global model group manager instance
model_group_manager = ModelGroupManager()

# Global Redis manager instance (will be set by main.py)
from app.redis import RedisManager
redis_manager = None
