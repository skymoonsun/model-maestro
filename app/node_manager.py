"""Node Manager - Ollama node discovery and health management"""

import asyncio
import logging
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime
import httpx

from app.upstream_urls import compose_upstream_url, is_openai_compatible
from app.model_metadata import context_length_from_openai_model, context_length_from_show
from app.node_credentials import (
    CredentialUnavailable,
    headers_to_persist,
    resolve_node_secrets,
    routing_node_dict,
    seal_routing_nodes,
    unseal_routing_nodes,
    upstream_auth_headers,
)

from app.repositories.node_repository import (
    NodeRepository,
    NodeModelRepository,
    NodeLoadMetricRepository
)

logger = logging.getLogger(__name__)


class NodeManager:
    """
    Manages Ollama nodes and model discovery.
    
    Responsibilities:
    - Node health checks
    - Model discovery from nodes
    - Model location tracking
    - Cache management
    """
    
    def __init__(self):
        self._model_cache: Dict[str, List[Dict[str, Any]]] = {}  # model_name -> nodes
        self._cache_valid = False
        self._http_client: Optional[httpx.AsyncClient] = None
    
    async def get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client with conservative connection limits to avoid starving streaming."""
        if self._http_client is None or self._http_client.is_closed:
            limits = httpx.Limits(
                max_keepalive_connections=20,
                max_connections=40,
                keepalive_expiry=120,
            )
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=5.0),
                limits=limits,
            )
        return self._http_client
    
    async def close(self):
        """Close HTTP client"""
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
    
    async def health_check_node(
        self,
        base_url: str,
        api_key: Optional[str] = None,
        timeout: float = 5.0,
        node_type: str = 'ollama',
        headers: Optional[Dict[str, str]] = None,
        oauth_tokens: Optional[Dict[str, Any]] = None,
        project_id: Optional[str] = None,
        aws_secret_key: Optional[str] = None,
        aws_region: Optional[str] = None,
        aws_session_token: Optional[str] = None,
        bedrock_auth_mode: Optional[str] = None,
        health_check_url: Optional[str] = None,
        auto_cookie_refresh: bool = False,
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, str]]]:
        """
        Check if a node is healthy.

        Args:
            base_url: Node base URL
            api_key: Optional API key
            timeout: Request timeout
            node_type: 'ollama', 'vllm', 'openai', 'antigravity', 'bedrock' or 'cursor'
            headers: Optional custom headers
            oauth_tokens: Google OAuth tokens (for antigravity)
            project_id: Google project ID (for antigravity)
            aws_secret_key: AWS Secret Access Key (for bedrock)
            aws_region: AWS Region (for bedrock)
            aws_session_token: AWS Session Token (for bedrock)
            health_check_url: Optional custom health check endpoint URL

        Returns:
            Tuple of (is_healthy, error_message)
        """
        # Antigravity nodes use Google v1internal health check
        if node_type == 'antigravity':
            if not oauth_tokens:
                return False, "Missing OAuth tokens for antigravity node", None
            from app.google_proxy import health_check_antigravity
            # The check calls the API the node serves traffic through, and
            # that call is tied to the node's project.
            is_healthy, error = await health_check_antigravity(
                oauth_tokens, timeout=timeout, project_id=project_id
            )
            return is_healthy, error, None

        # Cursor nodes: simple Bearer API key health check
        if node_type == 'cursor':
            from app.cursor_proxy import cursor_credentials_configured, health_check_cursor
            if not cursor_credentials_configured(api_key):
                return False, "Missing or invalid Cursor API key for cursor node", None
            is_healthy, error = await health_check_cursor(
                api_key=api_key or "",
                base_url=base_url,
                timeout=max(timeout, 10.0),
            )
            return is_healthy, error, None

        # Bedrock nodes: IAM or API key + region (secret not required for api_key mode)
        if node_type == 'bedrock':
            from app.bedrock_proxy import bedrock_credentials_configured, health_check_bedrock

            if not bedrock_credentials_configured(
                api_key=api_key,
                secret_key=aws_secret_key,
                region=aws_region,
                bedrock_auth_mode=bedrock_auth_mode,
            ):
                return False, "Missing Bedrock credentials or region for bedrock node", None

            bedrock_timeout = max(timeout, 12.0)
            is_healthy, error = await health_check_bedrock(
                access_key=api_key or "",
                secret_key=aws_secret_key,
                region=aws_region or "",
                session_token=aws_session_token,
                timeout=bedrock_timeout,
                bedrock_auth_mode=bedrock_auth_mode,
            )
            return is_healthy, error, None

        try:
            client = await self.get_client()
            request_headers = {}
            if headers:
                request_headers.update(headers)
            if api_key and "Authorization" not in request_headers:
                request_headers["Authorization"] = f"Bearer {api_key}"

            # Use custom health check URL if provided, otherwise fall back to node type default
            if health_check_url:
                health_url = health_check_url
            elif is_openai_compatible(node_type):
                health_url = compose_upstream_url(base_url, "/v1/models", node_type)
            else:
                health_url = f"{base_url.rstrip('/')}/api/tags"

            response = await client.get(
                health_url,
                headers=request_headers,
                timeout=timeout
            )

            if response.status_code == 200:
                return True, None, None

            # WAF challenge detection
            if auto_cookie_refresh and response.status_code in (302, 401, 403, 405, 407):
                from app.waf_cookie_handler import refresh_waf_cookie
                refreshed, updated_headers, refresh_error = await refresh_waf_cookie(
                    base_url=base_url,
                    api_key=api_key,
                    node_type=node_type,
                    existing_headers=headers,
                    health_check_url=health_check_url,
                    timeout=timeout,
                )
                if refreshed and updated_headers:
                    # Retry health check with refreshed cookie
                    request_headers_retry = {}
                    request_headers_retry.update(updated_headers)
                    if api_key and "Authorization" not in request_headers_retry:
                        request_headers_retry["Authorization"] = f"Bearer {api_key}"
                    retry_response = await client.get(
                        health_url,
                        headers=request_headers_retry,
                        timeout=timeout,
                    )
                    if retry_response.status_code == 200:
                        return True, None, updated_headers
                    return False, f"HTTP {retry_response.status_code} after cookie refresh", updated_headers
                return False, f"HTTP {response.status_code} (cookie refresh failed: {refresh_error})", None

            return False, f"HTTP {response.status_code}", None

        except httpx.TimeoutException:
            return False, "Request timeout", None
        except httpx.ConnectError as e:
            return False, f"Connection error: {str(e)}", None
        except Exception as e:
            logger.error(f"Health check error for {base_url}: {e}")
            return False, str(e), None

    async def health_check_node_row(
        self,
        node: Any,
        timeout: float = 5.0,
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Health-check a node row with the secrets it actually uses.

        Resolves the node's vault credential (or the columns on its own row),
        runs ``health_check_node`` and returns ``(healthy, error,
        headers_to_store)``. ``headers_to_store`` is what should be written to
        ``nodes.headers`` when the check captured a refreshed WAF cookie —
        without the credential's auth headers. A node whose credential is
        disabled or unreadable is reported unhealthy without being called.
        """
        try:
            secrets = resolve_node_secrets(node)
        except CredentialUnavailable as exc:
            return False, str(exc), None

        node_headers = getattr(node, 'headers', None)
        is_healthy, error, updated_headers = await self.health_check_node(
            secrets.base_url or node.base_url,
            secrets.bearer_key,
            timeout=timeout,
            node_type=getattr(node, 'node_type', 'ollama'),
            headers=secrets.headers_for(node_headers),
            oauth_tokens=secrets.oauth_tokens,
            project_id=secrets.project_id,
            aws_secret_key=secrets.aws_secret_access_key,
            aws_region=secrets.aws_region,
            aws_session_token=secrets.aws_session_token,
            bedrock_auth_mode=getattr(node, 'bedrock_auth_mode', None),
            health_check_url=getattr(node, 'health_check_url', None),
            auto_cookie_refresh=getattr(node, 'auto_cookie_refresh', False),
        )
        return is_healthy, error, headers_to_persist(updated_headers, node_headers, secrets.auth_headers)

    async def discover_models_from_node(
        self,
        base_url: str,
        api_key: Optional[str] = None,
        timeout: float = 30.0,
        node_type: str = 'ollama',
        headers: Optional[Dict[str, str]] = None,
        oauth_tokens: Optional[Dict[str, Any]] = None,
        project_id: Optional[str] = None,
        aws_secret_key: Optional[str] = None,
        aws_region: Optional[str] = None,
        aws_session_token: Optional[str] = None,
        bedrock_auth_mode: Optional[str] = None,
        auto_cookie_refresh: bool = False,
    ) -> Tuple[bool, List[Dict[str, Any]], Optional[str], Optional[Dict[str, str]]]:
        """
        Discover models from a node.

        Args:
            base_url: Node base URL
            api_key: Optional API key
            timeout: Request timeout
            node_type: 'ollama', 'vllm', 'openai', 'antigravity', 'bedrock' or 'cursor'
            headers: Optional custom headers
            oauth_tokens: Google OAuth tokens (for antigravity)
            project_id: Google project ID (for antigravity)
            aws_secret_key: AWS Secret Access Key (for bedrock)
            aws_region: AWS Region (for bedrock)
            aws_session_token: AWS Session Token (for bedrock)

        Returns:
            Tuple of (success, models_list, error_message)
        """
        # Antigravity nodes use Google v1internal model discovery
        if node_type == 'antigravity':
            if not oauth_tokens:
                return False, [], "Missing OAuth tokens for antigravity node", None
            from app.google_proxy import discover_antigravity_models
            success, models, error = await discover_antigravity_models(oauth_tokens, project_id)
            return success, models, error, None

        # Bedrock nodes use AWS ListFoundationModels discovery
        if node_type == 'bedrock':
            from app.bedrock_proxy import bedrock_credentials_configured, discover_bedrock_models

            if not bedrock_credentials_configured(
                api_key=api_key,
                secret_key=aws_secret_key,
                region=aws_region,
                bedrock_auth_mode=bedrock_auth_mode,
            ):
                return False, [], "Missing AWS credentials or region for bedrock node", None
            success, models, error = await discover_bedrock_models(
                access_key=api_key,
                secret_key=aws_secret_key,
                region=aws_region,
                session_token=aws_session_token,
                bedrock_auth_mode=bedrock_auth_mode,
            )
            return success, models, error, None

        # Cursor nodes use Cursor AI model discovery
        if node_type == 'cursor':
            from app.cursor_proxy import cursor_credentials_configured, discover_cursor_models

            if not cursor_credentials_configured(api_key):
                return False, [], "Missing or invalid Cursor API key for cursor node", None
            success, models, error = await discover_cursor_models(
                api_key=api_key or "",
                base_url=base_url,
                timeout=timeout,
            )
            return success, models, error, None

        try:
            client = await self.get_client()
            request_headers = {}
            if headers:
                request_headers.update(headers)
            if api_key:
                request_headers["Authorization"] = f"Bearer {api_key}"

            # Use different discovery endpoint based on node type
            if is_openai_compatible(node_type):
                discovery_url = compose_upstream_url(base_url, "/v1/models", node_type)
            else:
                discovery_url = f"{base_url.rstrip('/')}/api/tags"

            response = await client.get(
                discovery_url,
                headers=request_headers,
                timeout=timeout
            )

            if response.status_code != 200:
                # WAF challenge detection
                if auto_cookie_refresh and response.status_code in (302, 401, 403, 405, 407):
                    from app.waf_cookie_handler import refresh_waf_cookie
                    refreshed, updated_headers, refresh_error = await refresh_waf_cookie(
                        base_url=base_url,
                        api_key=api_key,
                        node_type=node_type,
                        existing_headers=headers,
                        timeout=timeout,
                    )
                    if refreshed and updated_headers:
                        request_headers_retry = {}
                        request_headers_retry.update(updated_headers)
                        if api_key:
                            request_headers_retry["Authorization"] = f"Bearer {api_key}"
                        retry_response = await client.get(
                            discovery_url,
                            headers=request_headers_retry,
                            timeout=timeout,
                        )
                        if retry_response.status_code == 200:
                            data = retry_response.json()
                            result_models = []
                            if is_openai_compatible(node_type):
                                models = data.get("data", [])
                                for model in models:
                                    result_models.append({
                                        "name": model.get("id"),
                                        "size": None,
                                        "digest": None,
                                        "modified_at": None,
                                        "details": {"max_model_len": model.get("max_model_len")},
                                        "family": None,
                                        "context_length": context_length_from_openai_model(model),
                                    })
                            else:
                                models = data.get("models", [])
                                for model in models:
                                    result_models.append({
                                        "name": model.get("name"),
                                        "size": model.get("size"),
                                        "digest": model.get("digest"),
                                        "modified_at": model.get("modified_at"),
                                        "details": model.get("details", {}),
                                        "family": model.get("details", {}).get("family") if isinstance(model.get("details"), dict) else None
                                    })
                            return True, result_models, None, updated_headers
                        return False, [], f"HTTP {retry_response.status_code} after cookie refresh", updated_headers
                    return False, [], f"HTTP {response.status_code} (cookie refresh failed: {refresh_error})", None

                return False, [], f"HTTP {response.status_code}", None

            data = response.json()
            result_models = []

            if is_openai_compatible(node_type):
                # OpenAI-compatible nodes return {"object": "list", "data": [{"id": "model-name", ...}]}
                models = data.get("data", [])
                for model in models:
                    result_models.append({
                        "name": model.get("id"),
                        "size": None,
                        "digest": None,
                        "modified_at": None,
                        "details": {"max_model_len": model.get("max_model_len")},
                        "family": None,
                        "context_length": context_length_from_openai_model(model),
                    })
            else:
                # Ollama returns {"models": [{"name": "...", ...}]}
                models = data.get("models", [])
                for model in models:
                    result_models.append({
                        "name": model.get("name"),
                        "size": model.get("size"),
                        "digest": model.get("digest"),
                        "modified_at": model.get("modified_at"),
                        "details": model.get("details", {}),
                        "family": model.get("details", {}).get("family") if isinstance(model.get("details"), dict) else None
                    })

            return True, result_models, None, None

        except httpx.TimeoutException:
            return False, [], "Request timeout", None
        except httpx.ConnectError as e:
            return False, [], f"Connection error: {str(e)}", None
        except Exception as e:
            logger.error(f"Discovery error for {base_url}: {e}")
            return False, [], str(e), None

    async def sync_node_models(
        self,
        node_id: int,
        session
    ) -> Dict[str, Any]:
        """
        Sync models from a specific node to database.

        Returns:
            Dict with sync statistics
        """
        node_repo = NodeRepository(session)
        model_repo = NodeModelRepository(session)

        # Get node info
        node = await node_repo.get_by_id(node_id)
        if not node:
            return {"success": False, "error": "Node not found"}

        # Secrets come from the node's vault credential, or from its own row
        # when it has none.
        try:
            secrets = resolve_node_secrets(node)
        except CredentialUnavailable as exc:
            await node_repo.update_health_status(node_id, "unhealthy", str(exc))
            return {
                "success": False,
                "node_id": node_id,
                "node_name": node.name,
                "error": str(exc)
            }

        # Discover models (is_available is preserved by upsert;
        # models removed from the node are NOT marked unavailable —
        # the admin may have intentionally disabled a model.)
        node_headers = getattr(node, 'headers', None)
        success, models, error, updated_headers = await self.discover_models_from_node(
            secrets.base_url or node.base_url,
            secrets.bearer_key,
            node_type=getattr(node, 'node_type', 'ollama'),
            headers=secrets.headers_for(node_headers),
            oauth_tokens=secrets.oauth_tokens,
            project_id=secrets.project_id,
            aws_secret_key=secrets.aws_secret_access_key,
            aws_region=secrets.aws_region,
            aws_session_token=secrets.aws_session_token,
            bedrock_auth_mode=getattr(node, 'bedrock_auth_mode', None),
            auto_cookie_refresh=getattr(node, 'auto_cookie_refresh', False),
        )

        # Persist refreshed WAF cookie if captured (never the credential's
        # own auth headers, which were only laid over the node's for the call)
        to_store = headers_to_persist(updated_headers, node_headers, secrets.auth_headers)
        if to_store:
            await node_repo.update(node_id, headers=to_store)

        if not success:
            # Update node health status
            await node_repo.update_health_status(node_id, "unhealthy", error)
            return {
                "success": False,
                "node_id": node_id,
                "node_name": node.name,
                "error": error
            }

        # Update node health status
        await node_repo.update_health_status(node_id, "healthy")

        # Upsert models (metadata only — is_available is never touched)
        synced_models = []
        for model_data in models:
            model = await model_repo.upsert(
                node_id=node_id,
                model_name=model_data["name"],
                model_size=model_data.get("size"),
                model_family=model_data.get("family"),
                model_capabilities=model_data.get("details"),
                digest=model_data.get("digest"),
                modified_at=model_data.get("modified_at"),
                context_length=model_data.get("context_length"),
            )
            synced_models.append(model_data["name"])

        # Delete models that are no longer hosted on the node
        await model_repo.delete_stale_models(node_id, synced_models)

        # An Ollama listing carries no context length or capabilities; ask
        # /api/show for the models that still lack them.
        if getattr(node, 'node_type', 'ollama') == 'ollama':
            await self._backfill_ollama_metadata(session, node, secrets)

        # Invalidate cache (Redis + memory)
        await self.invalidate_cache()

        # Context lengths / capabilities are served from the mapping
        # manager's memory; let it see what this sync learned.
        from app.config import model_mapper
        await model_mapper.reload_node_metadata()

        return {
            "success": True,
            "node_id": node_id,
            "node_name": node.name,
            "synced_count": len(synced_models),
            "models": synced_models[:10] if synced_models else [],  # First 10 for preview
            "total_models": len(synced_models)
        }
    
    # /api/show calls made at once per node, and the number of consecutive
    # transport failures after which the node is left alone for this round.
    _BACKFILL_CONCURRENCY = 8
    _BACKFILL_GIVE_UP = 5

    async def _backfill_ollama_metadata(self, session, node: Any, secrets: Any) -> None:
        """Fill in context length / capabilities of an Ollama node's models from ``/api/show``.

        Only rows that still lack a value are asked about — asking for every
        model on every sync would be dozens of requests per node — and rows
        locked by an admin are never touched. The HTTP calls run concurrently;
        the rows are updated afterwards, one by one (a session must not be
        used concurrently).

        Never raises: metadata is a convenience and must not fail a node sync.
        """
        from sqlalchemy import or_, select
        from app.models_db import NodeModel

        try:
            rows = (await session.execute(
                select(NodeModel).where(
                    NodeModel.node_id == node.id,
                    NodeModel.metadata_locked.is_(False),
                    or_(NodeModel.context_length.is_(None), NodeModel.capabilities.is_(None)),
                ).order_by(NodeModel.id)
            )).scalars().all()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NodeSync] metadata backfill query failed for node {node.id}: {e}")
            return
        if not rows:
            return

        base = (secrets.base_url or node.base_url or "").rstrip("/")
        headers = upstream_auth_headers(
            secrets.bearer_key, secrets.headers_for(getattr(node, 'headers', None))
        )
        client = await self.get_client()
        gate = asyncio.Semaphore(self._BACKFILL_CONCURRENCY)
        failures = 0

        async def describe(model_name: str) -> Optional[Dict[str, Any]]:
            nonlocal failures
            async with gate:
                if failures >= self._BACKFILL_GIVE_UP:
                    return None
                try:
                    response = await client.post(
                        f"{base}/api/show",
                        json={"model": model_name, "name": model_name},
                        headers=headers,
                        timeout=15,
                    )
                except Exception:  # noqa: BLE001 — transport error: the node does not answer
                    failures += 1
                    return None
                # The node answered, so it is alive — whatever it said.
                failures = 0
                if response.status_code >= 400:
                    # This MODEL's problem (retired, broken file ...): it must
                    # not count against the node, or a few dead models would
                    # block the healthy ones next to them.
                    return None
                try:
                    data = response.json()
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None

        try:
            answers = await asyncio.gather(*(describe(row.model_name) for row in rows))
            filled = 0
            for row, data in zip(rows, answers):
                if not data:
                    continue
                context_length = context_length_from_show(data)
                if context_length:
                    row.context_length = context_length
                capabilities = data.get("capabilities")
                if isinstance(capabilities, list) and capabilities:
                    row.capabilities = [str(c) for c in capabilities]
                filled += 1
            await session.commit()
            logger.info(f"[NodeSync] node {node.id}: metadata read for {filled}/{len(rows)} models")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[NodeSync] metadata backfill failed for node {node.id}: {e}")

    async def _sync_node_with_own_session(self, node_id: int) -> Dict[str, Any]:
        """Sync a single node using its own DB session (safe for concurrent use)."""
        from app.database import async_session_maker

        async with async_session_maker() as session:
            result = await self.sync_node_models(node_id, session)
            await session.commit()
            return result

    async def sync_all_nodes(
        self,
        session,
        *,
        auto_sync_only: bool = False,
    ) -> Dict[str, Any]:
        """
        Sync models from all active nodes concurrently.
        Each sync gets its own session to avoid SQLAlchemy concurrency issues.

        When auto_sync_only is True, only nodes with auto_sync_enabled are synced
        (used by the periodic background discovery task).

        Returns:
            Dict with overall sync statistics
        """
        import asyncio as _asyncio

        node_repo = NodeRepository(session)
        nodes = await node_repo.list_active()
        if auto_sync_only:
            nodes = [n for n in nodes if n.auto_sync_enabled]

        # Sync all nodes concurrently, each with its own session
        results = await _asyncio.gather(
            *[self._sync_node_with_own_session(node.id) for node in nodes],
            return_exceptions=True
        )

        total_synced = 0
        failed_nodes = []

        for result in results:
            if isinstance(result, Exception):
                failed_nodes.append("unknown")
                logger.error(f"Node sync error: {result}")
                continue
            if result["success"]:
                total_synced += result["total_models"]
            else:
                failed_nodes.append(result.get("node_name", "unknown"))

        # Invalidate cache (Redis + memory)
        await self.invalidate_cache()

        return {
            "total_nodes": len(nodes),
            "successful_nodes": len(nodes) - len(failed_nodes),
            "failed_nodes": failed_nodes,
            "total_models": total_synced,
            "results": results
        }
    
    async def get_nodes_for_model(
        self,
        model_name: str,
        session=None,
        *,
        include_unavailable: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Get all nodes that have a specific model.
        Uses Redis as primary cache, falls back to DB on miss.

        Args:
            model_name: The model name to look up
            session: Optional DB session (only used on cache miss)
            include_unavailable: Include nodes where the model is synced but marked unavailable

        Returns:
            List of node dicts with load info
        """
        from app.redis import redis_manager, CACHE_KEYS, CACHE_TTL
        cache_key = CACHE_KEYS["MODEL_NODES"].format(model_name=model_name)
        if include_unavailable:
            cache_key = f"{cache_key}:all"

        # Try Redis first
        if redis_manager:
            try:
                cached = await redis_manager.get(cache_key)
                if cached:
                    cached_nodes = unseal_routing_nodes(cached)
                    if cached_nodes is not None:
                        return cached_nodes
            except Exception:
                pass

        # Fallback to DB — open our own session if caller didn't provide one
        if session is None:
            from app.database import async_session_maker
            async with async_session_maker() as db_session:
                return await self.get_nodes_for_model(
                    model_name,
                    db_session,
                    include_unavailable=include_unavailable,
                )

        model_repo = NodeModelRepository(session)
        nodes = await model_repo.get_nodes_for_model(
            model_name,
            include_unavailable=include_unavailable,
        )

        # Store in Redis for next time. The dicts carry resolved secrets, so
        # those fields are encrypted before they leave the process.
        if redis_manager:
            try:
                await redis_manager.set(
                    cache_key, seal_routing_nodes(nodes), expire=CACHE_TTL["MODEL_NODES"]
                )
            except Exception:
                pass

        return nodes
    
    async def get_model_location(
        self,
        display_name: str,
        real_name: str
    ) -> Optional[Dict[str, Any]]:
        """
        Find the best node for a model.

        Args:
            display_name: User-facing model name
            real_name: Actual model name in Ollama

        Returns:
            Node dict or None if not found
        """
        # Try real_name first
        nodes = await self.get_nodes_for_model(real_name)

        if not nodes:
            # Try display_name as fallback
            nodes = await self.get_nodes_for_model(display_name)

        if not nodes:
            return None

        # Return first available node (will be load-balanced later)
        return nodes[0]
    
    async def get_model_distribution(self, session) -> List[Dict[str, Any]]:
        """
        Get distribution of all models across nodes.
        For frontend display.
        """
        model_repo = NodeModelRepository(session)
        return await model_repo.get_model_distribution()

    async def get_all_active_healthy_nodes(self) -> List[Dict[str, Any]]:
        """
        Get all active, healthy nodes (fallback for unmapped/unsynced models).

        Excludes specialized-provider nodes (antigravity/bedrock/cursor): they only
        ever serve their own small, fixed model catalog through a dedicated proxy
        contract (app/google_proxy.py, app/bedrock_proxy.py, app/cursor_proxy.py) and
        can never satisfy an arbitrary raw model string the way a generic ollama/vllm
        passthrough node can. Including them here just guarantees a wasted/failing
        node-retry attempt (or worse, an unhandled error) for a model they never had.
        """
        from app.database import async_session_maker
        from app.repositories.node_repository import NodeRepository

        try:
            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                nodes = await node_repo.list_active()
                nodes = [n for n in nodes if getattr(n, 'node_type', 'ollama') not in ('antigravity', 'bedrock', 'cursor')]
                out: List[Dict[str, Any]] = []
                for node in nodes:
                    if node.health_status not in ("healthy", "unknown"):
                        continue
                    try:
                        out.append(routing_node_dict(node))
                    except CredentialUnavailable as exc:
                        # One unusable credential must not empty the whole list.
                        logger.error(f"[NodeManager] node {node.id} ({node.name}) skipped: {exc}")
                return out
        except Exception as e:
            logger.error(f"[NodeManager] Error fetching active nodes: {e}")
            return []

    async def invalidate_cache(self):
        """Invalidate model cache in both memory and Redis"""
        self._model_cache.clear()

        from app.redis import redis_manager, CACHE_KEYS
        if redis_manager:
            try:
                # Delete model nodes cache by pattern
                pattern = CACHE_KEYS["MODEL_NODES"].replace("{model_name}", "*")
                deleted = await redis_manager.delete_pattern(pattern)
                logger.info(f"[CacheInvalidate] Deleted {deleted} model_nodes keys via pattern '{pattern}'")
                # Also delete node loads and active nodes
                await redis_manager.delete(CACHE_KEYS["NODE_LOADS"])
                await redis_manager.delete(CACHE_KEYS["ACTIVE_NODES"])
                logger.info("[CacheInvalidate] NODE_LOADS and ACTIVE_NODES deleted")
            except Exception as e:
                logger.warning(f"[CacheInvalidate] Error: {e}")
    
    async def pull_model_to_node(
        self,
        node_id: int,
        model_name: str,
        stream: bool = True,
        session = None
    ):
        """
        Pull a model to a specific node.
        
        Streams progress updates.
        """
        node_repo = NodeRepository(session)
        node = await node_repo.get_by_id(node_id)
        
        if not node:
            raise ValueError(f"Node {node_id} not found")
        
        client = await self.get_client()
        secrets = resolve_node_secrets(node)
        request_headers = upstream_auth_headers(
            secrets.bearer_key, secrets.headers_for(getattr(node, 'headers', None))
        )

        url = f"{(secrets.base_url or node.base_url).rstrip('/')}/api/pull"

        async with client.stream(
            "POST",
            url,
            json={"name": model_name, "stream": stream},
            headers=request_headers,
            timeout=600.0  # 10 minutes
        ) as response:
            if response.status_code != 200:
                error = await response.aread()
                raise Exception(f"Failed to pull model: {error.decode()}")
            
            buffer = b""
            async for chunk in response.aiter_bytes():
                buffer += chunk

                # Guard against unbounded buffer growth
                if len(buffer) > 10 * 1024 * 1024:
                    logger.warning(f"[PULL] Buffer exceeded 10MB, discarding")
                    buffer = b""
                    continue

                # Yield complete lines
                while b'\n' in buffer:
                    line, buffer = buffer.split(b'\n', 1)
                    if line:
                        try:
                            data = line.decode('utf-8')
                            yield data
                        except UnicodeDecodeError:
                            pass
            
            # Yield remaining buffer
            if buffer:
                try:
                    yield buffer.decode('utf-8')
                except UnicodeDecodeError:
                    pass
        
        # Sync models after pull
        await self.sync_node_models(node_id, session)
    
    async def pull_model_to_all_nodes(
        self,
        model_name: str,
        stream: bool = True,
        session = None
    ):
        """
        Pull a model to all active nodes.
        
        Yields progress from each node.
        """
        node_repo = NodeRepository(session)
        nodes = await node_repo.list_active()
        
        for node in nodes:
            yield f'{{"status": "pulling_to_node", "node": "{node.name}"}}\n'
            
            try:
                async for chunk in self.pull_model_to_node(
                    node.id,
                    model_name,
                    stream,
                    session
                ):
                    yield chunk
            except Exception as e:
                yield f'{{"error": "Failed to pull to {node.name}: {str(e)}"}}\n'
    
    async def get_all_models_from_nodes(self) -> Dict[str, Any]:
        """
        Fetch models from the database (node_models table).

        Uses DB instead of live HTTP discovery so antigravity/bedrock/vllm/ollama
        models all appear consistently. Relies on sync_node_models() / background
        tasks keeping node_models up to date.

        Returns Ollama-compatible format: {"models": [...], "nodes_queried": int, "nodes_failed": int}
        """
        from app.database import async_session_maker
        from app.repositories.node_repository import NodeModelRepository, NodeRepository

        try:
            async with async_session_maker() as session:
                node_repo = NodeRepository(session)
                nodes = await node_repo.list_active()
                healthy_nodes = [n for n in nodes if n.health_status in ("healthy", "unknown")]
                healthy_node_ids = {n.id for n in healthy_nodes}

                model_repo = NodeModelRepository(session)
                db_models = await model_repo.get_all_available_models()

                seen_names: set[str] = set()
                merged_models: List[Dict[str, Any]] = []
                for m in db_models:
                    if m.node_id not in healthy_node_ids:
                        continue
                    name = m.model_name
                    if not name or name in seen_names:
                        continue
                    seen_names.add(name)
                    merged_models.append({
                        "name": name,
                        "size": m.model_size,
                        "digest": m.digest,
                        "modified_at": m.modified_at.isoformat() if m.modified_at else None,
                        "details": m.model_capabilities or {},
                        "family": m.model_family,
                    })

                logger.info(
                    f"[ModelAggregation] DB scan returned {len(merged_models)} unique models "
                    f"from {len(healthy_nodes)} healthy node(s)"
                )
                return {
                    "models": merged_models,
                    "nodes_queried": len(healthy_nodes),
                    "nodes_failed": 0,
                }

        except Exception as e:
            logger.error(f"[ModelAggregation] Error reading models from DB: {e}", exc_info=True)
            return {"models": [], "nodes_queried": 0, "nodes_failed": 0}

    async def get_node_models(self, node_id: int, session) -> List[Dict[str, Any]]:
        """Get all models for a specific node"""
        model_repo = NodeModelRepository(session)
        models = await model_repo.get_models_for_node(node_id)
        
        return [
            {
                "model_name": m.model_name,
                "model_size": m.model_size,
                "model_family": m.model_family,
                "model_capabilities": m.model_capabilities,
                "digest": m.digest,
                "is_available": m.is_available,
                "last_seen": m.last_seen.isoformat() if m.last_seen else None
            }
            for m in models
        ]


# Global instance
node_manager = NodeManager()