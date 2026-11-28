"""
Admin Model Management - Ollama + vLLM entegrasyonu + capabilities yonetimi.

Endpoints:
    GET  /admin/models/ollama          -> Ollama'daki tum modelleri listele
    GET  /admin/models/vllm            -> vLLM node'larindaki modelleri listele
    POST /admin/models/show            -> Tek model detayi (Ollama /api/show)
    POST /admin/models/pull            -> Model pull (streaming progress)
    DELETE /admin/models/ollama/{name} -> Ollama'dan model sil
    POST /admin/models/sync-capabilities  -> Tum mapped modellerin capabilities'ini sync et
    PATCH /admin/models/{display_name}/capabilities -> Manuel capabilities guncelle
    PATCH /admin/models/nodes/{node_id}/{model_name}/available -> Toggle model availability
"""

import asyncio
import httpx
import json
import logging
from collections import defaultdict
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.auth import verify_admin
from app.config import get_settings, model_mapper, format_context_length
from app.node_credentials import CredentialUnavailable, routing_node_dict, upstream_auth_headers
from app.upstream_urls import OPENAI_COMPATIBLE_NODE_TYPES, compose_upstream_url, is_openai_compatible
from app.models import (
    ModelPullRequest,
    OllamaModelListItem,
    VllmModelListItem,
    ModelShowResponse,
    ModelMappingResponse,
    ModelMetadataResponse,
    ModelMetadataUpdateRequest,
    SyncCapabilitiesResponse,
    SyncVllmMetaResponse,
)
import pydantic

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/models", tags=["Admin - Ollama Models"])


def _get_ollama_url() -> str:
    """Ollama base URL'ini doner"""
    return get_settings().ollama_base_url


# =============================================================================
# Full Model Catalog (for access assignment)
# =============================================================================

@router.get("/catalog")
async def list_model_catalog(admin: str = Depends(verify_admin)):
    """
    Full selectable model catalog for access assignment.

    Mirrors what /v1/models and /api/tags expose to clients, but as an admin
    superset that is NOT filtered by any single user's access. Includes:
      - mapped display names
      - unmapped real model names (models that have no mapping)
      - catalog-visible model groups (active, list_in_catalog, >=1 active member)

    Returns: {"models": [{"name": str, "kind": "mapped"|"unmapped"|"group"}]}
    """
    from app.node_manager import node_manager
    from app.config import model_group_manager

    await model_mapper.ensure_loaded()
    await model_group_manager.ensure_loaded()

    all_models_response = await node_manager.get_all_models_from_nodes()

    items: List[Dict[str, Any]] = []
    seen: set[str] = set()

    # Real models from healthy nodes -> reverse-map to display names.
    # Unmapped models surface under their original real name (same as /v1/models).
    for model in (all_models_response.get("models") or []):
        real_name = model.get("name") or model.get("model")
        if not real_name:
            continue
        has_mapping = real_name in model_mapper._reverse_mappings
        for display_name in model_mapper.get_all_display_names_for_real_name(real_name):
            if display_name in seen:
                continue
            seen.add(display_name)
            items.append({"name": display_name, "kind": "mapped" if has_mapping else "unmapped"})

    # Catalog-visible groups (admin superset: ignore per-user access).
    # Same criteria as get_visible_catalog_group_names() minus the user check.
    for group_name, data in model_group_manager._groups.items():
        group = data["group"]
        if not group.is_active or not getattr(group, "list_in_catalog", False):
            continue
        member_names = [m.model_display_name for m in (data.get("members") or []) if m.is_active]
        if not member_names:
            continue
        if group_name in seen:
            continue
        seen.add(group_name)
        items.append({"name": group_name, "kind": "group"})

    # Groups first, then alphabetical by name (case-insensitive).
    kind_order = {"group": 0, "mapped": 1, "unmapped": 2}
    items.sort(key=lambda x: (kind_order.get(x["kind"], 3), x["name"].lower()))

    return {"models": items}


# =============================================================================
# Ollama Model Listesi
# =============================================================================

@router.get("/ollama", response_model=List[OllamaModelListItem])
async def list_ollama_models(admin: str = Depends(verify_admin)):
    """
    Tum saglikli node'lardaki modelleri listele (aggregate) -- inactive modeller dahil.

    Her model icin proxy'deki mapping bilgisi de eklenir:
    - is_mapped: Bu model bir mapping'e sahip mi?
    - display_name: Proxy'deki display name (varsa)
    - nodes: Bu model hangi node'larda mevcut
    - is_available: Aktif/pasif durumu
    """
    from app.database import async_session_maker
    from app.repositories.node_repository import NodeModelRepository, NodeRepository

    # Build model-to-nodes mapping from database (all models, including inactive)
    model_nodes_map: Dict[str, List[str]] = {}
    db_is_available: Dict[str, bool] = {}
    merged_models: List[Dict[str, Any]] = []

    try:
        async with async_session_maker() as session:
            node_repo = NodeRepository(session)
            nodes = await node_repo.list_active()
            healthy_nodes = [n for n in nodes if n.health_status in ("healthy", "unknown") and n.node_type == 'ollama']
            healthy_node_ids = {n.id for n in healthy_nodes}

            model_repo = NodeModelRepository(session)
            all_db_models = await model_repo.get_all_models()

            seen_names: set[str] = set()
            for m in all_db_models:
                if m.node_id not in healthy_node_ids:
                    continue
                name = m.model_name
                if not name:
                    continue

                # Always add the node to model_nodes_map, even for duplicate model names
                node = next((n for n in healthy_nodes if n.id == m.node_id), None)
                if node:
                    if name not in model_nodes_map:
                        model_nodes_map[name] = []
                    if node.name not in model_nodes_map[name]:
                        model_nodes_map[name].append(node.name)

                # Only add to merged_models once — first occurrence wins for metadata
                if name in seen_names:
                    continue
                seen_names.add(name)
                db_is_available[name] = bool(m.is_available)
                merged_models.append({
                    "name": name,
                    "size": m.model_size,
                    "digest": m.digest,
                    "modified_at": m.modified_at.isoformat() if m.modified_at else None,
                    "details": m.model_capabilities or {},
                    "family": m.model_family,
                })
    except Exception as e:
        logger.warning(f"[AdminModelList] Error reading models from DB: {e}")

    models = merged_models

    # Mapping bilgisini ekle
    await model_mapper.ensure_loaded()
    result = []
    for m in models:
        model_name = m.get("name", "")

        options = [model_name]
        if ":" not in model_name:
            options.append(f"{model_name}:latest")
        elif model_name.endswith(":latest"):
            options.append(model_name.replace(":latest", ""))

        mapped_display = None
        context_length = None
        capabilities = None
        for opt in options:
            disp_names = model_mapper.get_all_display_names_for_real_name(opt)
            if disp_names and disp_names != [opt]:
                mapped_display = disp_names[0]
                context_length = model_mapper.get_context_length(opt)
                capabilities = model_mapper.get_capabilities(opt)
                break

        if not mapped_display:
            context_length = model_mapper.get_context_length(model_name)
            capabilities = model_mapper.get_capabilities(model_name)

        model_node_list = model_nodes_map.get(model_name)

        result.append(OllamaModelListItem(
            name=model_name,
            model=m.get("model"),
            size=m.get("size"),
            digest=m.get("digest"),
            modified_at=m.get("modified_at"),
            details=m.get("details"),
            is_mapped=mapped_display is not None,
            display_name=mapped_display,
            is_available=db_is_available.get(model_name, True),
            nodes=model_node_list,
            context_length=context_length,
            capabilities=capabilities,
        ))

    return result


# =============================================================================
# vLLM Model Listesi
# =============================================================================

@router.get("/vllm", response_model=List[VllmModelListItem])
async def list_vllm_models(admin: str = Depends(verify_admin)):
    """
    Tum vLLM node'larindaki modelleri listele.

    node_models tablosundan vLLM node_type'a sahip node'larin modellerini doner.
    """
    from app.database import async_session_maker
    from app.repositories.node_repository import NodeModelRepository
    from sqlalchemy import select, and_
    from app.models_db import OllamaNode, NodeModel

    async with async_session_maker() as session:
        result = await session.execute(
            select(NodeModel, OllamaNode)
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(
                and_(
                    OllamaNode.node_type.in_(OPENAI_COMPATIBLE_NODE_TYPES),
                    OllamaNode.is_active == True,
                )
            )
            .order_by(NodeModel.model_name, OllamaNode.priority.desc())
        )

        await model_mapper.ensure_loaded()

        items = []
        for model, node in result.all():
            model_name = model.model_name

            # Check mapping
            options = [model_name]
            if ":" not in model_name:
                options.append(f"{model_name}:latest")
            elif model_name.endswith(":latest"):
                options.append(model_name.replace(":latest", ""))

            mapped_display = None
            context_length = None
            capabilities = None
            for opt in options:
                disp_names = model_mapper.get_all_display_names_for_real_name(opt)
                if disp_names and disp_names != [opt]:
                    mapped_display = disp_names[0]
                    # Fetch context length and capabilities from mapping
                    ctx = model_mapper.get_context_length(opt)
                    if ctx:
                        context_length = ctx
                    caps = model_mapper.get_capabilities(opt)
                    if caps:
                        capabilities = caps
                    break

            # Extract max_model_len from stored capabilities (JSONB)
            max_model_len = None
            if isinstance(model.model_capabilities, dict):
                max_model_len = model.model_capabilities.get("max_model_len")

            items.append(VllmModelListItem(
                name=model_name,
                node_name=node.name,
                node_id=node.id,
                base_url=node.base_url,
                model_size=model.model_size,
                model_family=model.model_family,
                digest=model.digest,
                modified_at=model.modified_at.isoformat() if model.modified_at else None,
                is_mapped=mapped_display is not None,
                display_name=mapped_display,
                is_available=model.is_available,
                context_length=context_length,
                capabilities=capabilities,
                max_model_len=max_model_len,
            ))

        return items


# =============================================================================
# Antigravity Model Listesi
# =============================================================================

@router.get("/antigravity", response_model=List[VllmModelListItem])
async def list_antigravity_models(admin: str = Depends(verify_admin)):
    """
    Tum antigravity node'larindaki modelleri listele.

    node_models tablosundan antigravity node_type'a sahip node'larin modellerini doner.
    """
    from app.database import async_session_maker
    from app.repositories.node_repository import NodeModelRepository
    from sqlalchemy import select, and_
    from app.models_db import OllamaNode, NodeModel

    async with async_session_maker() as session:
        result = await session.execute(
            select(NodeModel, OllamaNode)
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(
                and_(
                    OllamaNode.node_type == 'antigravity',
                    OllamaNode.is_active == True,
                )
            )
            .order_by(NodeModel.model_name, OllamaNode.priority.desc())
        )

        await model_mapper.ensure_loaded()

        items = []
        for model, node in result.all():
            model_name = model.model_name

            options = [model_name]
            if ":" not in model_name:
                options.append(f"{model_name}:latest")
            elif model_name.endswith(":latest"):
                options.append(model_name.replace(":latest", ""))

            mapped_display = None
            context_length = None
            capabilities = None
            for opt in options:
                disp_names = model_mapper.get_all_display_names_for_real_name(opt)
                if disp_names and disp_names != [opt]:
                    mapped_display = disp_names[0]
                    ctx = model_mapper.get_context_length(opt)
                    if ctx:
                        context_length = ctx
                    caps = model_mapper.get_capabilities(opt)
                    if caps:
                        capabilities = caps
                    break

            items.append(VllmModelListItem(
                name=model_name,
                node_name=node.name,
                node_id=node.id,
                base_url=node.base_url,
                model_size=model.model_size,
                model_family=model.model_family,
                digest=model.digest,
                modified_at=model.modified_at.isoformat() if model.modified_at else None,
                is_mapped=mapped_display is not None,
                display_name=mapped_display,
                is_available=model.is_available,
                context_length=context_length,
                capabilities=capabilities,
                max_model_len=None,
            ))

        return items


# =============================================================================
# Bedrock Model Listesi
# =============================================================================

@router.get("/bedrock", response_model=List[VllmModelListItem])
async def list_bedrock_models(admin: str = Depends(verify_admin)):
    """
    Tum bedrock node'larindaki modelleri listele.

    node_models tablosundan bedrock node_type'a sahip node'larin modellerini doner.
    """
    from app.database import async_session_maker
    from app.repositories.node_repository import NodeModelRepository
    from sqlalchemy import select, and_
    from app.models_db import OllamaNode, NodeModel

    async with async_session_maker() as session:
        result = await session.execute(
            select(NodeModel, OllamaNode)
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(
                and_(
                    OllamaNode.node_type == 'bedrock',
                    OllamaNode.is_active == True,
                )
            )
            .order_by(NodeModel.model_name, OllamaNode.priority.desc())
        )

        await model_mapper.ensure_loaded()

        items = []
        for model, node in result.all():
            model_name = model.model_name

            options = [model_name]
            if ":" not in model_name:
                options.append(f"{model_name}:latest")
            elif model_name.endswith(":latest"):
                options.append(model_name.replace(":latest", ""))

            mapped_display = None
            context_length = None
            capabilities = None
            for opt in options:
                disp_names = model_mapper.get_all_display_names_for_real_name(opt)
                if disp_names and disp_names != [opt]:
                    mapped_display = disp_names[0]
                    ctx = model_mapper.get_context_length(opt)
                    if ctx:
                        context_length = ctx
                    caps = model_mapper.get_capabilities(opt)
                    if caps:
                        capabilities = caps
                    break

            items.append(VllmModelListItem(
                name=model_name,
                node_name=node.name,
                node_id=node.id,
                base_url=node.base_url,
                model_size=model.model_size,
                model_family=model.model_family,
                digest=model.digest,
                modified_at=model.modified_at.isoformat() if model.modified_at else None,
                is_mapped=mapped_display is not None,
                display_name=mapped_display,
                is_available=model.is_available,
                context_length=context_length,
                capabilities=capabilities,
                max_model_len=None,
            ))

        return items


@router.get("/cursor", response_model=List[VllmModelListItem])
async def list_cursor_models(admin: str = Depends(verify_admin)):
    """
    Tum cursor node'larindaki modelleri listele.

    node_models tablosundan cursor node_type'a sahip node'larin modellerini doner.
    """
    from app.database import async_session_maker
    from app.repositories.node_repository import NodeModelRepository
    from sqlalchemy import select, and_
    from app.models_db import OllamaNode, NodeModel

    async with async_session_maker() as session:
        result = await session.execute(
            select(NodeModel, OllamaNode)
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(
                and_(
                    OllamaNode.node_type == 'cursor',
                    OllamaNode.is_active == True,
                )
            )
            .order_by(NodeModel.model_name, OllamaNode.priority.desc())
        )

        await model_mapper.ensure_loaded()

        items = []
        for model, node in result.all():
            model_name = model.model_name

            options = [model_name]
            if ":" not in model_name:
                options.append(f"{model_name}:latest")
            elif model_name.endswith(":latest"):
                options.append(model_name.replace(":latest", ""))

            mapped_display = None
            context_length = None
            capabilities = None
            for opt in options:
                disp_names = model_mapper.get_all_display_names_for_real_name(opt)
                if disp_names and disp_names != [opt]:
                    mapped_display = disp_names[0]
                    ctx = model_mapper.get_context_length(opt)
                    if ctx:
                        context_length = ctx
                    caps = model_mapper.get_capabilities(opt)
                    if caps:
                        capabilities = caps
                    break

            items.append(VllmModelListItem(
                name=model_name,
                node_name=node.name,
                node_id=node.id,
                base_url=node.base_url,
                model_size=model.model_size,
                model_family=model.model_family,
                digest=model.digest,
                modified_at=model.modified_at.isoformat() if model.modified_at else None,
                is_mapped=mapped_display is not None,
                display_name=mapped_display,
                is_available=model.is_available,
                context_length=context_length,
                capabilities=capabilities,
                max_model_len=None,
            ))

        return items


# =============================================================================
# Model Availability Toggle
# =============================================================================

class ToggleModelAvailableRequest(pydantic.BaseModel):
    is_available: bool


@router.patch("/nodes/{node_id}/{model_name:path}/available")
@router.patch("/nodes/{node_id}/{model_name:path}/available")
async def toggle_model_available(
    node_id: int,
    model_name: str,
    request: ToggleModelAvailableRequest,
    admin: str = Depends(verify_admin)
):
    """
    Bir modelin node uzerindeki aktif/pasif durumunu degistir.

    is_available=False yapilan modeller /v1/models listesinde gorunmez
    ve proxy uzerinden erisilemez.
    """
    from app.repositories.node_repository import NodeModelRepository
    from app.database import async_session_maker

    async with async_session_maker() as session:
        repo = NodeModelRepository(session)
        model = await repo.get_by_node_and_name(node_id, model_name)

        if not model:
            raise HTTPException(
                status_code=404,
                detail=f"Model '{model_name}' not found on node {node_id}"
            )

        model.is_available = request.is_available
        await session.commit()
        await session.refresh(model)

    _invalidate_models_cache()
    await _invalidate_model_redis_cache(model_name)

    return {
        "success": True,
        "node_id": node_id,
        "model_name": model_name,
        "is_available": model.is_available,
    }


def _invalidate_models_cache():
    """Clear public model list caches so /v1/models and /api/tags refresh."""
    import app.main as main_mod
    main_mod._models_cache.clear()
    main_mod._models_cache_ts = 0.0


async def _invalidate_model_redis_cache(model_name: str):
    """Delete Redis cache entries for a specific model so LB picks up availability changes."""
    from app.redis import redis_manager, CACHE_KEYS
    if redis_manager:
        try:
            cache_key = CACHE_KEYS["MODEL_NODES"].format(model_name=model_name)
            deleted = await redis_manager.delete(cache_key)
            logger.info(f"[CacheInvalidate] Deleted Redis key for model '{model_name}': {deleted}")
        except Exception as e:
            logger.warning(f"[CacheInvalidate] Error deleting Redis key for {model_name}: {e}")


# =============================================================================
# Model Availability Batch Toggle (by model name across all nodes)
# =============================================================================

@router.patch("/{model_name:path}/available")
async def toggle_model_available_batch(
    model_name: str,
    request: ToggleModelAvailableRequest,
    admin: str = Depends(verify_admin)
):
    """
    Bir model adini tum node'larda ayni aktif/pasif duruma getir.

    Admin model listesinde (Ollama tab) isimli modeller aggregate listing ile gosterilir.
    Kullanici burada toggle yapinca bu endpoint calisir ve model adina sahip tum
    NodeModel kayitlari islenebilir.
    """
    from sqlalchemy import select
    from app.database import async_session_maker
    from app.models_db import NodeModel

    async with async_session_maker() as session:
        result = await session.execute(
            select(NodeModel).where(NodeModel.model_name == model_name)
        )
        matched = list(result.scalars().all())

        if not matched:
            raise HTTPException(
                status_code=404,
                detail=f"Model '{model_name}' not found on any node"
            )

        updated = 0
        for model in matched:
            model.is_available = request.is_available
            updated += 1

        await session.commit()

    _invalidate_models_cache()
    await _invalidate_model_redis_cache(model_name)

    return {
        "success": True,
        "model_name": model_name,
        "is_available": request.is_available,
        "updated_nodes": updated,
    }


# =============================================================================
# Model Detay (Ollama Show)
# =============================================================================

@router.post("/show", response_model=ModelShowResponse)
async def show_model(
    name: str,
    admin: str = Depends(verify_admin)
):
    """
    Ollama'dan model detaylarini getir (/api/show).

    Modelin bulundugu node'a istek atilir. Bulunamazsa default node'a fallback edilir.
    Capabilities, details, model_info gibi bilgiler doner.
    query param: name=glm-5:cloud
    """
    from app.node_manager import node_manager
    from app.database import async_session_maker

    # Find which node has this model
    show_url = None
    try:
        async with async_session_maker() as session:
            nodes = await node_manager.get_nodes_for_model(name, session)
            if nodes:
                show_url = nodes[0]["base_url"].rstrip("/")
    except Exception:
        pass

    if not show_url:
        show_url = _get_ollama_url().rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                f"{show_url}/api/show",
                json={"name": name}
            )
            response.raise_for_status()
            data = response.json()
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Ollama'ya baglanilamadi: {str(e)}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=f"Model bulunamadi: {name}")

    return ModelShowResponse(
        name=name,
        capabilities=data.get("capabilities"),
        details=data.get("details"),
        model_info=data.get("model_info"),
        template=data.get("template"),
        modified_at=data.get("modified_at"),
    )


# =============================================================================
# Model Pull (Streaming)
# =============================================================================

@router.post("/pull")
async def pull_model(
    request: ModelPullRequest,
    admin: str = Depends(verify_admin)
):
    """
    Ollama'dan model pull et.

    stream=true ise streaming progress doner (NDJSON).
    stream=false ise tamamlaninca sonucu doner.
    """
    ollama_url = _get_ollama_url()

    if request.stream:
        async def stream_pull():
            try:
                async with httpx.AsyncClient(timeout=None) as client:
                    async with client.stream(
                        "POST",
                        f"{ollama_url}/api/pull",
                        json={"name": request.name, "stream": True},
                    ) as response:
                        async for line in response.aiter_lines():
                            if line.strip():
                                yield line + "\n"
            except httpx.RequestError as e:
                yield json.dumps({"error": f"Ollama baglanti hatasi: {str(e)}"}) + "\n"

        return StreamingResponse(
            stream_pull(),
            media_type="application/x-ndjson"
        )
    else:
        try:
            async with httpx.AsyncClient(timeout=None) as client:
                response = await client.post(
                    f"{ollama_url}/api/pull",
                    json={"name": request.name, "stream": False},
                )
                response.raise_for_status()
                return response.json()
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=f"Ollama'ya baglanilamadi: {str(e)}")
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=f"Pull hatasi: {e.response.text}")


# =============================================================================
# Model Sil (Ollama'dan)
# =============================================================================

@router.delete("/ollama/{model_name:path}", status_code=200)
async def delete_ollama_model(
    model_name: str,
    admin: str = Depends(verify_admin)
):
    """
    Ollama sunucusundan modeli sil.

    DIKKAT: Bu sadece Ollama'dan siler, proxy mapping'i kalir.
    Mapping'i de silmek icin ayrica /admin/model-mappings/{display_name} DELETE kullanin.
    """
    ollama_url = _get_ollama_url()

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.request(
                "DELETE",
                f"{ollama_url}/api/delete",
                json={"name": model_name}
            )
            response.raise_for_status()
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Ollama'ya baglanilamadi: {str(e)}")
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=e.response.status_code, detail=f"Silme hatasi: {e.response.text}")

    return {"message": f"Model '{model_name}' Ollama'dan silindi", "model": model_name}


# =============================================================================
# Capabilities Sync
# =============================================================================

# Upper bound on concurrent upstream calls during a sync. Sequentially the
# request took (number of models x timeout) as soon as one node stopped
# answering, and timed out as a 500 in the admin UI.
_META_SYNC_CONCURRENCY = 8
# After this many consecutive transport failures a node is given up on and
# its remaining models are skipped.
_META_SYNC_NODE_GIVE_UP = 5


async def _sync_target_for(mapping: Any, session: Any) -> Dict[str, Any]:
    """The node that should answer for a mapping: ``{"base_url", "node_type", "node"}``.

    Prefers an Ollama node that lists the model (under its real name, then its
    display name), then an OpenAI-compatible one; falls back to the default
    Ollama URL when no node lists it.
    """
    from app.node_manager import node_manager

    try:
        for name in (mapping.real_name, mapping.display_name):
            nodes = await node_manager.get_nodes_for_model(name, session)
            if not nodes:
                continue
            ollama_nodes = [n for n in nodes if n.get('node_type') == 'ollama']
            vllm_nodes = [n for n in nodes if is_openai_compatible(n.get('node_type'))]
            chosen = ollama_nodes[0] if ollama_nodes else (vllm_nodes[0] if vllm_nodes else nodes[0])
            return {
                "base_url": chosen["base_url"].rstrip("/"),
                "node_type": chosen.get('node_type', 'ollama'),
                "node": chosen,
            }
    except Exception:
        pass
    return {"base_url": _get_ollama_url().rstrip("/"), "node_type": "ollama", "node": None}


async def _fetch_mapping_meta(client: httpx.AsyncClient, mapping: Any, target: Dict[str, Any]) -> Dict[str, Any]:
    """Ask the target node about one mapped model.

    Returns ``{"provider", "capabilities"}`` for Ollama (``/api/show``) or
    ``{"provider", "context_length"}`` for OpenAI-compatible nodes
    (``/v1/models``; ``context_length`` is None when the node does not report
    it). Raises ``httpx.HTTPStatusError`` when the node answers with an error
    status and a transport error when it does not answer at all.
    """
    base_url = target["base_url"]
    if is_openai_compatible(target["node_type"]):
        node = target["node"] or {}
        headers = upstream_auth_headers(node.get('api_key'), node.get('headers'))
        models_url = compose_upstream_url(base_url, "/v1/models", target["node_type"])
        response = await client.get(models_url, headers=headers, timeout=15)
        response.raise_for_status()
        max_model_len = None
        for m in response.json().get("data", []):
            if m.get("id") in (mapping.real_name, mapping.display_name):
                max_model_len = m.get("max_model_len")
                break
        return {"provider": "vLLM", "context_length": max_model_len}

    response = await client.post(f"{base_url}/api/show", json={"name": mapping.real_name})
    response.raise_for_status()
    return {"provider": "Ollama", "capabilities": response.json().get("capabilities", [])}


@router.post("/sync-capabilities", response_model=SyncCapabilitiesResponse)
async def sync_all_capabilities(admin: str = Depends(verify_admin)):
    """
    Pull the capabilities / context length of every mapped model from its node
    and store them on the mapping.

    Each model is asked from a node that lists it (``/api/show`` on Ollama,
    ``/v1/models`` on OpenAI-compatible nodes); a model no node lists is asked
    from the default Ollama URL.

    The calls run concurrently. A node that fails to answer
    ``_META_SYNC_NODE_GIVE_UP`` times in a row is given up on and its remaining
    models are reported as ``skipped``. An HTTP error status counts against
    the model, not the node.
    """
    from app.repositories.model_mapping_repository import ModelMappingRepository
    from app.database import async_session_maker

    results = []
    synced = 0
    failed = 0
    skipped = 0

    async with async_session_maker() as session:
        repo = ModelMappingRepository(session)
        mappings = await repo.list_all()

        # Node lookups share the session, so they run one after another; only
        # the upstream calls below are concurrent.
        targets = [await _sync_target_for(mapping, session) for mapping in mappings]

        consecutive_failures: Dict[str, int] = defaultdict(int)
        gate = asyncio.Semaphore(_META_SYNC_CONCURRENCY)

        async def fetch(client: httpx.AsyncClient, mapping: Any, target: Dict[str, Any]) -> Dict[str, Any]:
            base_url = target["base_url"]

            def given_up() -> bool:
                return consecutive_failures[base_url] >= _META_SYNC_NODE_GIVE_UP

            if given_up():
                return {"status": "skipped", "error": f"node {base_url} is not responding"}
            async with gate:
                if given_up():  # it may have been given up on while this call was queued
                    return {"status": "skipped", "error": f"node {base_url} is not responding"}
                try:
                    meta = await _fetch_mapping_meta(client, mapping, target)
                except httpx.HTTPStatusError as e:
                    # The node answered: retired model, broken file... Its other
                    # models are fine, so this does not count against the node.
                    consecutive_failures[base_url] = 0
                    return {"status": "failed", "error": str(e)}
                except Exception as e:  # noqa: BLE001 — one model never fails the whole sync
                    consecutive_failures[base_url] += 1
                    return {"status": "failed", "error": str(e)}
            consecutive_failures[base_url] = 0
            return {"status": "synced", **meta}

        async with httpx.AsyncClient(timeout=15) as client:
            outcomes = await asyncio.gather(*(
                fetch(client, mapping, target) for mapping, target in zip(mappings, targets)
            ))

        for mapping, outcome in zip(mappings, outcomes):
            row = {"display_name": mapping.display_name, "real_name": mapping.real_name}
            if outcome["status"] == "synced":
                if "capabilities" in outcome:
                    mapping.capabilities = outcome["capabilities"]
                if outcome.get("context_length"):
                    mapping.context_length = outcome["context_length"]
                row.update(
                    capabilities=mapping.capabilities,
                    context_length=mapping.context_length,
                    status="synced",
                    provider=outcome["provider"],
                )
                synced += 1
                logger.info(
                    f"Model meta synced ({outcome['provider']}): {mapping.display_name} -> "
                    f"capabilities={mapping.capabilities}, ctx={mapping.context_length}"
                )
            else:
                # Keep whatever is stored.
                row.update(capabilities=mapping.capabilities, status=outcome["status"], error=outcome["error"])
                if outcome["status"] == "skipped":
                    skipped += 1
                else:
                    failed += 1
                    logger.warning(f"Capabilities sync failed: {mapping.display_name} - {outcome['error']}")
            results.append(row)

        if skipped:
            logger.warning(f"Capabilities sync: skipped {skipped} model(s) on node(s) that stopped responding")

        await session.commit()

    # Refresh the in-memory mappings
    await model_mapper.reload()

    return SyncCapabilitiesResponse(
        synced=synced,
        failed=failed,
        skipped=skipped,
        results=results
    )


# =============================================================================
# vLLM Metadata Sync
# =============================================================================

@router.post("/sync-vllm-meta", response_model=SyncVllmMetaResponse)
async def sync_vllm_meta(admin: str = Depends(verify_admin)):
    """
    Tum aktif vLLM node'larindan /v1/models cekerek max_model_len'i NodeModel DB'ye yaz.
    """
    from app.repositories.node_repository import NodeRepository, NodeModelRepository
    from app.database import async_session_maker

    results = []
    synced = 0
    failed = 0

    async with async_session_maker() as session:
        node_repo = NodeRepository(session)
        model_repo = NodeModelRepository(session)

        # All OpenAI-compatible nodes, with the secrets they actually use
        # (a node that points at a vault credential has no key on its row).
        vllm_nodes = []
        for node in await node_repo.list_all():
            if not is_openai_compatible(node.node_type):
                continue
            try:
                routed = routing_node_dict(node)
            except CredentialUnavailable as exc:
                failed += 1
                results.append({"node": node.name, "status": "failed", "error": str(exc)})
                continue
            vllm_nodes.append({**routed, "id": node.id, "name": node.name})

        async with httpx.AsyncClient(timeout=15) as client:
            for node_info in vllm_nodes:
                node_id = node_info['id']
                base_url = node_info['base_url'].rstrip('/')
                headers = upstream_auth_headers(node_info.get('api_key'), node_info.get('headers'))

                try:
                    response = await client.get(
                        compose_upstream_url(base_url, "/v1/models", node_info.get('node_type') or 'vllm'),
                        headers=headers,
                        timeout=15
                    )
                    response.raise_for_status()
                    data = response.json()
                    models_list = data.get("data", [])

                    for m in models_list:
                        model_id = m.get("id")
                        max_model_len = m.get("max_model_len")
                        if model_id and max_model_len:
                            # Update NodeModel.model_capabilities with max_model_len
                            existing = await model_repo.get_by_node_and_name(node_id, model_id)
                            if existing:
                                caps = existing.model_capabilities or {}
                                if isinstance(caps, dict):
                                    caps["max_model_len"] = max_model_len
                                else:
                                    caps = {"max_model_len": max_model_len}
                                existing.model_capabilities = caps
                                await session.commit()
                                results.append({
                                    "model": model_id,
                                    "node": node_info['name'],
                                    "max_model_len": max_model_len,
                                    "status": "synced"
                                })
                                synced += 1
                            else:
                                # Model not in DB yet, skip
                                results.append({
                                    "model": model_id,
                                    "node": node_info['name'],
                                    "status": "skipped",
                                    "error": "Model not found in DB, run node sync first"
                                })

                except Exception as e:
                    results.append({
                        "node": node_info['name'],
                        "status": "failed",
                        "error": str(e)
                    })
                    failed += 1
                    logger.warning(f"vLLM meta sync failed for node {node_info['name']}: {e}")

    return SyncVllmMetaResponse(
        synced=synced,
        failed=failed,
        results=results
    )


# =============================================================================
# Model metadata set by hand (works for models without a mapping)
# =============================================================================

@router.patch("/{model_name:path}/metadata", response_model=ModelMetadataResponse)
async def update_model_metadata(
    model_name: str,
    payload: ModelMetadataUpdateRequest,
    admin: str = Depends(verify_admin),
):
    """Set a model's context length / capabilities by hand.

    No mapping is needed: the values are written to the model's
    ``node_models`` rows, so this works for every discovered model. A model
    hosted on several nodes is updated on all of them.

    Writing a value LOCKS the rows: the next sync does not replace it with
    what the provider reports. That is the only way to describe models of
    providers that publish no context window. ``locked: false`` unlocks the
    rows and returns the model to automatic sync.

    Args:
        model_name: The real model name, as the node lists it.
        payload: The fields to change; a field that is not sent is left alone.

    Raises:
        HTTPException: 400 when nothing was sent, 404 when no node lists the model.
    """
    from sqlalchemy import select as _select

    from app.database import async_session_maker
    from app.models_db import NodeModel

    fields = payload.model_dump(exclude_unset=True)
    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update")

    async with async_session_maker() as session:
        rows = (await session.execute(
            _select(NodeModel).where(NodeModel.model_name == model_name).order_by(NodeModel.id)
        )).scalars().all()
        if not rows:
            raise HTTPException(status_code=404, detail=f"Model not found on any node: {model_name}")

        sets_a_value = fields.get("context_length") is not None or fields.get("capabilities") is not None
        for row in rows:
            if "context_length" in fields:
                row.context_length = fields["context_length"]
            if "capabilities" in fields:
                row.capabilities = fields["capabilities"]
            if "locked" in fields:
                row.metadata_locked = bool(fields["locked"])
            elif sets_a_value:
                # A value typed in without saying anything about the lock:
                # lock it, or the next sync would quietly take it back.
                row.metadata_locked = True
        await session.commit()
        first = rows[0]
        result = ModelMetadataResponse(
            name=model_name,
            updated_rows=len(rows),
            context_length=first.context_length,
            capabilities=list(first.capabilities) if first.capabilities else None,
            metadata_locked=bool(first.metadata_locked),
        )

    # Requests read these values from memory; make the change visible now.
    await model_mapper.reload_node_metadata()
    return result


# =============================================================================
# Manuel Capabilities Override
# =============================================================================

@router.patch("/{display_name}/capabilities", response_model=ModelMappingResponse)
async def update_model_capabilities(
    display_name: str,
    capabilities: List[str],
    admin: str = Depends(verify_admin)
):
    """
    Bir modelin capabilities'ini manuel olarak guncelle.

    Body: ["completion", "tools", "thinking", "vision"]
    """
    from app.repositories.model_mapping_repository import ModelMappingRepository
    from app.database import async_session_maker

    async with async_session_maker() as session:
        repo = ModelMappingRepository(session)
        await repo.update_capabilities(display_name, capabilities)
        mapping = await repo.get_by_display_name(display_name)

        if not mapping:
            raise HTTPException(status_code=404, detail=f"Model mapping bulunamadi: {display_name}")

    # Cache'i yenile
    await model_mapper.reload()

    nids = sorted({n.id for n in (mapping.nodes or [])})
    node_name = None
    node_type = None
    names: list[str] = []
    types: list[str | None] = []
    if nids:
        from app.repositories.node_repository import NodeRepository
        async with async_session_maker() as session:
            node_repo = NodeRepository(session)
            for nid in nids:
                node = await node_repo.get_by_id(nid)
                names.append(node.name if node else f"#{nid}")
                types.append(node.node_type if node else None)
            if nids:
                node = await node_repo.get_by_id(nids[0])
                if node:
                    node_name = node.name
                    node_type = node.node_type

    return ModelMappingResponse(
        display_name=mapping.display_name,
        real_name=mapping.real_name,
        node_ids=nids,
        node_names=names or None,
        node_types=types or None,
        node_id=nids[0] if nids else None,
        node_name=node_name,
        node_type=node_type,
        context_length=mapping.context_length,
        context_length_display=format_context_length(mapping.context_length) if mapping.context_length else None,
        capabilities=mapping.capabilities,
        created_at=mapping.created_at.isoformat() if mapping.created_at else None,
    )
