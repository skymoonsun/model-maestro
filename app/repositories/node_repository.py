"""Repository for OllamaNode operations"""

import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from sqlalchemy import select, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models_db import OllamaNode, NodeModel, NodeLoadMetric

logger = logging.getLogger(__name__)


class NodeRepository:
    """Repository for OllamaNode CRUD operations"""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def create(
        self,
        name: str,
        base_url: str,
        api_key: Optional[str] = None,
        priority: int = 0,
        weight: int = 100,
        is_active: bool = True,
        node_type: str = 'ollama',
        warmup_enabled: bool = True,
        auto_sync_enabled: bool = True,
        health_check_url: Optional[str] = None,
        code: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
        oauth_tokens: Optional[Dict[str, Any]] = None,
        project_id: Optional[str] = None,
        aws_secret_key: Optional[str] = None,
        aws_region: Optional[str] = None,
        aws_session_token: Optional[str] = None,
        bedrock_auth_mode: Optional[str] = None,
        scoped_models: bool = False,
        auto_cookie_refresh: bool = False
    ) -> OllamaNode:
        """Create a new Ollama node"""
        node = OllamaNode(
            name=name,
            base_url=base_url,
            api_key=api_key,
            priority=priority,
            weight=weight,
            is_active=is_active,
            node_type=node_type,
            warmup_enabled=warmup_enabled,
            auto_sync_enabled=auto_sync_enabled,
            health_check_url=health_check_url,
            code=code,
            headers=headers,
            oauth_tokens=oauth_tokens,
            project_id=project_id,
            aws_secret_key=aws_secret_key,
            aws_region=aws_region,
            aws_session_token=aws_session_token,
            bedrock_auth_mode=bedrock_auth_mode,
            scoped_models=scoped_models,
            auto_cookie_refresh=auto_cookie_refresh,
            health_status='unknown'
        )
        self.session.add(node)
        await self.session.commit()
        await self.session.refresh(node)
        return node
    
    async def get_by_id(self, node_id: int) -> Optional[OllamaNode]:
        """Get node by ID"""
        result = await self.session.execute(
            select(OllamaNode).where(OllamaNode.id == node_id)
        )
        return result.scalar_one_or_none()
    
    async def get_by_name(self, name: str) -> Optional[OllamaNode]:
        """Get node by name"""
        result = await self.session.execute(
            select(OllamaNode).where(OllamaNode.name == name)
        )
        return result.scalar_one_or_none()

    async def get_by_code(self, code: str) -> Optional[OllamaNode]:
        """Get node by routing code"""
        result = await self.session.execute(
            select(OllamaNode).where(OllamaNode.code == code)
        )
        return result.scalar_one_or_none()

    async def list_all(self, active_only: bool = False) -> List[OllamaNode]:
        """List all nodes"""
        query = select(OllamaNode).order_by(OllamaNode.priority.desc())
        if active_only:
            query = query.where(OllamaNode.is_active == True)
        result = await self.session.execute(query)
        return list(result.scalars().all())
    
    async def list_active(self) -> List[OllamaNode]:
        """List all active nodes"""
        return await self.list_all(active_only=True)
    
    async def update(
        self,
        node_id: int,
        **kwargs
    ) -> Optional[OllamaNode]:
        """Update node fields"""
        node = await self.get_by_id(node_id)
        if not node:
            return None
        
        for key, value in kwargs.items():
            if hasattr(node, key):
                setattr(node, key, value)
        
        await self.session.commit()
        await self.session.refresh(node)
        return node
    
    async def delete(self, node_id: int) -> bool:
        """Delete a node"""
        node = await self.get_by_id(node_id)
        if not node:
            return False
        
        await self.session.delete(node)
        await self.session.commit()
        return True
    
    async def update_health_status(
        self,
        node_id: int,
        status: str,
        error_message: Optional[str] = None
    ) -> Optional[OllamaNode]:
        """Update node health status"""
        from datetime import datetime, timezone
        update_kwargs = {"health_status": status}
        if status != "unknown":
            update_kwargs["last_health_check"] = datetime.now(timezone.utc)
        return await self.update(node_id, **update_kwargs)
    
    async def get_nodes_with_models(self) -> List[Dict[str, Any]]:
        """Get all nodes with their models"""
        result = await self.session.execute(
            select(OllamaNode)
            .options(selectinload(OllamaNode.node_models))
            .order_by(OllamaNode.priority.desc())
        )
        nodes = result.scalars().all()
        
        return [
            {
                "id": node.id,
                "name": node.name,
                "base_url": node.base_url,
                "api_key": node.api_key,
                "api_key_set": bool(node.api_key),
                "priority": node.priority,
                "weight": node.weight,
                "is_active": node.is_active,
                "node_type": node.node_type,
                "warmup_enabled": node.warmup_enabled,
                "auto_sync_enabled": node.auto_sync_enabled,
                "code": node.code,
                "headers": node.headers,
                "oauth_tokens": node.oauth_tokens,
                "project_id": node.project_id,
                "aws_secret_key": node.aws_secret_key,
                "aws_region": node.aws_region,
                "aws_session_token": node.aws_session_token,
                "bedrock_auth_mode": node.bedrock_auth_mode,
                "scoped_models": node.scoped_models,
                "auto_cookie_refresh": node.auto_cookie_refresh if node.auto_cookie_refresh is not None else False,
                "health_status": node.health_status,
                "last_health_check": node.last_health_check.isoformat() if node.last_health_check else None,
                "created_at": node.created_at.isoformat() if node.created_at else None,
                "updated_at": node.updated_at.isoformat() if node.updated_at else None,
                "model_count": len(node.node_models),
                "models": [
                    {
                        "model_name": m.model_name,
                        "model_size": m.model_size,
                        "model_family": m.model_family,
                        "is_available": m.is_available
                    }
                    for m in node.node_models
                ]
            }
            for node in nodes
        ]


class NodeModelRepository:
    """Repository for NodeModel operations"""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def upsert(
        self,
        node_id: int,
        model_name: str,
        model_size: Optional[int] = None,
        model_family: Optional[str] = None,
        model_capabilities: Optional[Dict[str, Any]] = None,
        digest: Optional[str] = None,
        modified_at: Optional[str] = None
    ) -> NodeModel:
        """Create or update a node model"""
        # Try to find existing
        result = await self.session.execute(
            select(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    NodeModel.model_name == model_name
                )
            )
        )
        model = result.scalar_one_or_none()
        
        # Parse modified_at from ISO string if needed (Ollama returns string)
        modified_dt: Optional[datetime] = None
        if modified_at:
            if isinstance(modified_at, str):
                try:
                    s = modified_at.replace('Z', '+00:00')
                    # Python fromisoformat supports max 6 fractional digits
                    if '.' in s and '+' in s:
                        pos = s.index('.') + 1
                        end = s.index('+')
                        frac = s[pos:end]
                        if len(frac) > 6:
                            s = s[:pos + 6] + s[end:]
                    modified_dt = datetime.fromisoformat(s)
                except (ValueError, TypeError):
                    pass
            elif isinstance(modified_at, datetime):
                modified_dt = modified_at

        if model:
            # Update
            model.model_size = model_size
            model.model_family = model_family
            model.model_capabilities = model_capabilities
            model.digest = digest
            model.modified_at = modified_dt
            model.last_seen = datetime.now(timezone.utc)
            # is_available korunur — admin manuel set etmis olabilir
        else:
            # Create
            model = NodeModel(
                node_id=node_id,
                model_name=model_name,
                model_size=model_size,
                model_family=model_family,
                model_capabilities=model_capabilities,
                digest=digest,
                modified_at=modified_dt,
                is_available=True
            )
            self.session.add(model)
        
        await self.session.commit()
        await self.session.refresh(model)
        return model
    
    async def get_models_for_node(self, node_id: int) -> List[NodeModel]:
        """Get all models for a specific node"""
        result = await self.session.execute(
            select(NodeModel).where(NodeModel.node_id == node_id)
        )
        return list(result.scalars().all())

    async def get_available_models_for_node(self, node_id: int) -> List[NodeModel]:
        """Get models on a node that are marked available (eligible for warmup/routing)."""
        result = await self.session.execute(
            select(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    NodeModel.is_available == True,
                )
            )
        )
        return list(result.scalars().all())

    async def get_distinct_available_model_names(self) -> List[str]:
        """Distinct model names marked available on at least one node."""
        result = await self.session.execute(
            select(NodeModel.model_name)
            .where(NodeModel.is_available == True)
            .distinct()
            .order_by(NodeModel.model_name)
        )
        return [row[0] for row in result.all() if row[0]]

    async def get_by_node_and_name(self, node_id: int, model_name: str) -> Optional[NodeModel]:
        """Get a specific model by node_id and model_name"""
        result = await self.session.execute(
            select(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    NodeModel.model_name == model_name
                )
            )
        )
        return result.scalar_one_or_none()

    async def get_all_models(self) -> List[NodeModel]:
        """Get all models from all nodes (including inactive)"""
        result = await self.session.execute(select(NodeModel))
        return list(result.scalars().all())

    async def get_all_available_models(self) -> List[NodeModel]:
        """Get all available models from all nodes"""
        result = await self.session.execute(
            select(NodeModel).where(NodeModel.is_available == True)
        )
        return list(result.scalars().all())

    @staticmethod
    def _model_lookup_variants(model_name: str) -> List[str]:
        """Exact alias names for node_models (Claude API strips ``claude-`` prefix)."""
        if not model_name:
            return []
        variants: List[str] = []
        seen: set[str] = set()

        def add(value: str) -> None:
            if value and value not in seen:
                seen.add(value)
                variants.append(value)

        add(model_name)
        if model_name.startswith("claude-"):
            add(model_name[7:])
        else:
            add(f"claude-{model_name}")
        return variants

    async def get_nodes_for_model(
        self,
        model_name: str,
        *,
        include_unavailable: bool = False,
    ) -> List[Dict[str, Any]]:
        """Get all nodes that have a specific model (includes claude- prefix aliases).

        When ``include_unavailable`` is True, nodes are returned even if the model row
        is marked unavailable (used for model-group routing where members may be
        catalog-hidden but still routable via the group).
        """
        from app.models_db import OllamaNode

        lookup_names = self._model_lookup_variants(model_name)
        if not lookup_names:
            return []

        conditions = [
            NodeModel.model_name.in_(lookup_names),
            OllamaNode.is_active == True,
            OllamaNode.health_status == 'healthy',
        ]
        if not include_unavailable:
            conditions.append(NodeModel.is_available == True)

        result = await self.session.execute(
            select(NodeModel, OllamaNode)
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(and_(*conditions))
            .order_by(OllamaNode.priority.desc())
        )
        
        nodes_out: List[Dict[str, Any]] = []
        seen_node_ids: set[int] = set()
        for _model, node in result.all():
            if node.id in seen_node_ids:
                continue
            seen_node_ids.add(node.id)
            nodes_out.append(
                {
                    "node_id": node.id,
                    "node_name": node.name,
                    "base_url": node.base_url,
                    "api_key": node.api_key,
                    "node_type": node.node_type,
                    "priority": node.priority,
                    "weight": node.weight,
                    "health_status": node.health_status,
                    "headers": node.headers,
                    "oauth_tokens": node.oauth_tokens,
                    "project_id": node.project_id,
                    "scoped_models": node.scoped_models,
                }
            )
        return nodes_out
    
    async def mark_unavailable(self, node_id: int, model_name: str) -> bool:
        """Mark a model as unavailable on a node"""
        result = await self.session.execute(
            select(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    NodeModel.model_name == model_name
                )
            )
        )
        model = result.scalar_one_or_none()
        
        if model:
            model.is_available = False
            await self.session.commit()
            return True
        return False
    
    async def mark_all_unavailable_for_node(self, node_id: int):
        """Mark all models on a node as unavailable (before fresh sync)"""
        result = await self.session.execute(
            select(NodeModel).where(NodeModel.node_id == node_id)
        )
        models = result.scalars().all()

        for model in models:
            model.is_available = False

        await self.session.commit()

    async def delete_stale_models(self, node_id: int, active_model_names: List[str]) -> int:
        """Delete models for a node that are not present in active_model_names."""
        from sqlalchemy import not_, delete
        if active_model_names:
            stmt = delete(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    not_(NodeModel.model_name.in_(active_model_names))
                )
            )
        else:
            stmt = delete(NodeModel).where(NodeModel.node_id == node_id)

        result = await self.session.execute(stmt)
        await self.session.commit()
        return result.rowcount

    async def delete_not_seen_since(self, node_id: int, hours: int = 24):
        """Delete models not seen in X hours"""
        from datetime import datetime, timedelta
        from sqlalchemy import delete
        
        cutoff = datetime.utcnow() - timedelta(hours=hours)
        
        await self.session.execute(
            delete(NodeModel).where(
                and_(
                    NodeModel.node_id == node_id,
                    NodeModel.last_seen < cutoff
                )
            )
        )
        await self.session.commit()
    
    async def has_any_available(self, model_name: str) -> bool:
        """Check if model_name exists with is_available=True on any node"""
        from sqlalchemy import func
        result = await self.session.execute(
            select(func.count(NodeModel.id)).where(
                and_(
                    NodeModel.model_name == model_name,
                    NodeModel.is_available == True
                )
            )
        )
        return (result.scalar() or 0) > 0

    async def model_exists(self, model_name: str) -> bool:
        """Check if model_name is registered in node_models (regardless of availability)"""
        from sqlalchemy import func
        result = await self.session.execute(
            select(func.count(NodeModel.id)).where(NodeModel.model_name == model_name)
        )
        return (result.scalar() or 0) > 0

    async def get_model_distribution(self) -> List[Dict[str, Any]]:
        """Get distribution of models across nodes - for frontend"""
        from sqlalchemy import func
        from app.models_db import OllamaNode

        # Get all unique models with their nodes
        result = await self.session.execute(
            select(
                NodeModel.model_name,
                func.count(NodeModel.node_id).label('node_count'),
                func.array_agg(OllamaNode.name).label('nodes')
            )
            .join(OllamaNode, NodeModel.node_id == OllamaNode.id)
            .where(
                and_(
                    NodeModel.is_available == True,
                    OllamaNode.is_active == True
                )
            )
            .group_by(NodeModel.model_name)
            .order_by(NodeModel.model_name)
        )

        return [
            {
                "model_name": row.model_name,
                "node_count": row.node_count,
                "nodes": row.nodes
            }
            for row in result.all()
        ]


class NodeLoadMetricRepository:
    """Repository for node load metrics"""
    
    def __init__(self, session: AsyncSession):
        self.session = session
    
    async def record_metric(
        self,
        node_id: int,
        active_requests: int,
        avg_response_time_ms: Optional[int] = None
    ) -> NodeLoadMetric:
        """Record a load metric for a node"""
        metric = NodeLoadMetric(
            node_id=node_id,
            active_requests=active_requests,
            avg_response_time_ms=avg_response_time_ms
        )
        self.session.add(metric)
        await self.session.commit()
        await self.session.refresh(metric)
        return metric
    
    async def increment_request_count(self, node_id: int):
        """Increment active request count for a node"""
        # Get current metric
        result = await self.session.execute(
            select(NodeLoadMetric)
            .where(NodeLoadMetric.node_id == node_id)
            .order_by(NodeLoadMetric.recorded_at.desc())
            .limit(1)
        )
        metric = result.scalar_one_or_none()
        
        if metric:
            metric.active_requests += 1
            metric.total_requests_today += 1
            metric.last_5_min_requests += 1
        else:
            # Create new metric
            metric = NodeLoadMetric(
                node_id=node_id,
                active_requests=1,
                total_requests_today=1,
                last_5_min_requests=1
            )
            self.session.add(metric)
        
        await self.session.commit()
    
    async def decrement_request_count(self, node_id: int):
        """Decrement active request count for a node"""
        result = await self.session.execute(
            select(NodeLoadMetric)
            .where(NodeLoadMetric.node_id == node_id)
            .order_by(NodeLoadMetric.recorded_at.desc())
            .limit(1)
        )
        metric = result.scalar_one_or_none()
        
        if metric and metric.active_requests > 0:
            metric.active_requests -= 1
            await self.session.commit()
    
    async def record_request(self, node_id: int, duration_ms: int, ok: bool) -> None:
        """Count one upstream attempt against this node.

        Called once per attempt, successful or not (see
        ``OllamaProxy._record_node_metric_bg``). Updates the node's latest
        metric row in place, creating it on the first request.
        ``avg_response_time_ms`` is ``sum_response_time_ms // total_requests``.

        Never raises: it runs fire-and-forget off the request path, and a
        metrics write must never surface in a response.
        """
        try:
            result = await self.session.execute(
                select(NodeLoadMetric)
                .where(NodeLoadMetric.node_id == node_id)
                .order_by(NodeLoadMetric.recorded_at.desc())
                .limit(1)
            )
            metric = result.scalar_one_or_none()

            safe_duration = max(int(duration_ms or 0), 0)
            now = datetime.now(timezone.utc)

            if metric is None:
                metric = NodeLoadMetric(
                    node_id=node_id,
                    active_requests=0,
                    total_requests_today=1,
                    total_requests=1,
                    sum_response_time_ms=safe_duration,
                    avg_response_time_ms=safe_duration,
                    error_count=0 if ok else 1,
                    last_request_at=now,
                )
                self.session.add(metric)
            else:
                metric.total_requests = (metric.total_requests or 0) + 1
                metric.sum_response_time_ms = (metric.sum_response_time_ms or 0) + safe_duration
                metric.avg_response_time_ms = metric.sum_response_time_ms // metric.total_requests
                if not ok:
                    metric.error_count = (metric.error_count or 0) + 1
                metric.total_requests_today = (metric.total_requests_today or 0) + 1
                metric.last_request_at = now

            await self.session.commit()
        except Exception as e:
            logger.error(f"Error recording node request metric for node {node_id}: {e}")
            try:
                await self.session.rollback()
            except Exception:
                pass

    @staticmethod
    def _counters(metric: NodeLoadMetric) -> Dict[str, Any]:
        """Lifetime counters of a metric row, with the derived error rate."""
        total_requests = metric.total_requests or 0
        error_count = metric.error_count or 0
        return {
            "total_requests": total_requests,
            "error_count": error_count,
            "error_rate": (error_count / total_requests) if total_requests else 0.0,
        }

    async def get_current_load(self, node_id: int) -> Optional[Dict[str, Any]]:
        """Get current load metric for a node"""
        result = await self.session.execute(
            select(NodeLoadMetric)
            .where(NodeLoadMetric.node_id == node_id)
            .order_by(NodeLoadMetric.recorded_at.desc())
            .limit(1)
        )
        metric = result.scalar_one_or_none()
        
        if metric:
            return {
                "node_id": metric.node_id,
                "active_requests": metric.active_requests,
                "total_requests_today": metric.total_requests_today,
                "avg_response_time_ms": metric.avg_response_time_ms,
                **self._counters(metric),
                "last_request_at": metric.last_request_at.isoformat() if metric.last_request_at else None,
                "recorded_at": metric.recorded_at.isoformat() if metric.recorded_at else None
            }
        return None
    
    async def get_all_loads(self) -> Dict[int, Dict[str, Any]]:
        """Get current load for all nodes"""
        from sqlalchemy import func
        
        # Get the latest metric for each node
        result = await self.session.execute(
            select(NodeLoadMetric)
            .distinct(NodeLoadMetric.node_id)
            .order_by(NodeLoadMetric.node_id, NodeLoadMetric.recorded_at.desc())
        )
        metrics = result.scalars().all()
        
        return {
            m.node_id: {
                "active_requests": m.active_requests,
                "total_requests_today": m.total_requests_today,
                "avg_response_time_ms": m.avg_response_time_ms,
                **self._counters(m),
            }
            for m in metrics
        }
    
    async def reset_daily_counters(self):
        """Reset daily counters (run at midnight)"""
        from sqlalchemy import update
        
        await self.session.execute(
            update(NodeLoadMetric).values(total_requests_today=0)
        )
        await self.session.commit()
    
    async def reset_5min_counters(self):
        """Reset 5-minute counters (run every 5 minutes)"""
        from sqlalchemy import update
        
        await self.session.execute(
            update(NodeLoadMetric).values(last_5_min_requests=0)
        )
        await self.session.commit()