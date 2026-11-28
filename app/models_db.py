"""SQLAlchemy database models"""

from sqlalchemy import Column, Integer, String, Text, Boolean, ForeignKey, DateTime, UniqueConstraint, Numeric, BigInteger, Table, Float
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.database import Base


model_group_member_nodes = Table(
    "model_group_member_nodes",
    Base.metadata,
    Column("member_id", Integer, ForeignKey("model_group_members.id", ondelete="CASCADE"), primary_key=True),
    Column("node_id", Integer, ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True),
    # Per-member node priority (higher = preferred). 0 = unset → fall back to the
    # node's own global priority. When the user orders preferred nodes (drag-sort),
    # these become distinct positive values and override the global node priority
    # for this group member only.
    Column("priority", Integer, nullable=False, server_default="0"),
)

model_mapping_nodes = Table(
    "model_mapping_nodes",
    Base.metadata,
    Column("mapping_id", Integer, ForeignKey("model_mappings.id", ondelete="CASCADE"), primary_key=True),
    Column("node_id", Integer, ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True),
)


class User(Base):
    """User model"""
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), unique=True, nullable=False, index=True)
    token = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    is_active = Column(Boolean, default=True, nullable=False)
    # "admin" may use /admin/*; everyone else is "user". The API key above
    # opens the model endpoints for either.
    role = Column(String(20), nullable=False, default="user", server_default="user")
    # Sign-in password (app/passwords.py); NULL = the account has none.
    hashed_password = Column(Text, nullable=True)
    # Raised to end every sign-in session issued so far (app/sessions.py).
    session_version = Column(Integer, nullable=False, default=0, server_default="0")
    
    # Relationships
    user_models = relationship("UserModel", back_populates="user", cascade="all, delete-orphan")
    
    def __repr__(self):
        return f"<User(username='{self.username}')>"


class ModelMapping(Base):
    """Model name mapping"""
    __tablename__ = "model_mappings"

    id = Column(Integer, primary_key=True, index=True)
    display_name = Column(String(255), nullable=False, index=True)  # not unique: one row per (display_name, real_name)
    real_name = Column(String(255), nullable=False)
    context_length = Column(Integer, nullable=True)  # Context window size in tokens (e.g., 131072 for 128K)
    capabilities = Column(ARRAY(String), nullable=True)  # ["completion", "tools", "thinking", "vision"]
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    nodes = relationship("OllamaNode", secondary=model_mapping_nodes)

    # A display name may map to several real names (one per node, say), but
    # the same pair is stored once.
    __table_args__ = (
        UniqueConstraint('display_name', 'real_name', name='uq_model_mappings_display_real'),
    )

    def __repr__(self):
        ctx = f", ctx={self.context_length}" if self.context_length else ""
        caps = f", caps={self.capabilities}" if self.capabilities else ""
        return f"<ModelMapping(display_name='{self.display_name}', real_name='{self.real_name}'{ctx}{caps})>"


class UserModel(Base):
    """User-Model relationship"""
    __tablename__ = "user_models"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    model_display_name = Column(String(255), nullable=True)
    has_all_models = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # Relationships
    user = relationship("User", back_populates="user_models")
    
    # Unique constraint
    __table_args__ = (
        UniqueConstraint('user_id', 'model_display_name', name='uq_user_model'),
    )
    
    def __repr__(self):
        return f"<UserModel(user_id={self.user_id}, model='{self.model_display_name}', all={self.has_all_models})>"

class UserNode(Base):
    """User-Node relationship for node-level access control"""
    __tablename__ = "user_nodes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User")
    node = relationship("OllamaNode")

    __table_args__ = (
        UniqueConstraint('user_id', 'node_id', name='uq_user_node'),
    )

    def __repr__(self):
        return f"<UserNode(user_id={self.user_id}, node_id={self.node_id})>"


class UserNodeModel(Base):
    """User-Node-Model relationship for fine-grained access control"""
    __tablename__ = "user_node_models"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    model_name = Column(String(255), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    user = relationship("User")
    node = relationship("OllamaNode")

    __table_args__ = (
        UniqueConstraint('user_id', 'node_id', 'model_name', name='uq_user_node_model'),
    )

    def __repr__(self):
        return f"<UserNodeModel(user_id={self.user_id}, node_id={self.node_id}, model='{self.model_name}')>"


class UserActivityLog(Base):
    """User activity log for tracking token usage and model access"""
    __tablename__ = "user_activity_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    model_name = Column(String(255), nullable=False)
    prompt_tokens = Column(Integer, default=0, nullable=False)
    completion_tokens = Column(Integer, default=0, nullable=False)
    total_tokens = Column(Integer, default=0, nullable=False)
    request_type = Column(String(50), nullable=False)  # generate, chat, embeddings, etc.
    source = Column(String(100), nullable=True)  # Cursor, Claude, OpenClaw, Ollama Native, OpenAI-Compatible, Grafana
    url_path = Column(String(500), nullable=True)  # Full request URL path
    status_code = Column(Integer, nullable=True)  # HTTP status: 200, 400, 429, 500
    duration_ms = Column(Integer, nullable=True)  # Request duration in milliseconds
    error_message = Column(Text, nullable=True)  # Error message for failed requests
    # The group the request was addressed to (model_name is the member that served it).
    model_group = Column(String(255), nullable=True, index=True)
    # The node that served the request; NULL when none did or it is not known.
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="SET NULL"), nullable=True, index=True)
    # Cost (app/pricing.py), written by the background log writer. cost_usd is
    # NULL when the model has no price; the two prices are the ones applied,
    # kept so that a later price change does not rewrite history.
    cached_tokens = Column(Integer, nullable=True)  # prompt tokens the provider read from its cache
    cost_usd = Column(Numeric(16, 8), nullable=True)
    price_input_per_1m = Column(Numeric(14, 6), nullable=True)
    price_output_per_1m = Column(Numeric(14, 6), nullable=True)
    billing_mode = Column(String(16), nullable=True)  # usage | flat | local | cache (a response-cache hit)
    # Response cache (app/response_cache.py): "hit" when the answer came from
    # the cache, with what asking a model again would have cost.
    cache_status = Column(String(16), nullable=True, index=True)
    cost_saved_usd = Column(Numeric(16, 8), nullable=True)
    # Id of the request's exported trace (app/services/request_trace.py), when tracing is on.
    trace_id = Column(String(32), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # Relationships
    user = relationship("User")
    
    def __repr__(self):
        return f"<UserActivityLog(user_id={self.user_id}, model='{self.model_name}', tokens={self.total_tokens})>"


class ModelPrice(Base):
    """What a model costs at a provider, in USD per one million tokens (app/pricing.py)."""
    __tablename__ = "model_prices"
    __table_args__ = (
        UniqueConstraint("provider_key", "model_key", name="uq_model_prices_provider_model"),
    )

    id = Column(Integer, primary_key=True, index=True)
    # "" = a price an admin entered for the model wherever it is served.
    provider_key = Column(String(100), nullable=False, default="", server_default="")
    model_key = Column(String(255), nullable=False, index=True)  # lower-cased model name
    display_name = Column(String(255), nullable=True)
    input_per_1m = Column(Numeric(14, 6), nullable=True)
    output_per_1m = Column(Numeric(14, 6), nullable=True)
    cache_read_per_1m = Column(Numeric(14, 6), nullable=True)
    cache_write_per_1m = Column(Numeric(14, 6), nullable=True)
    billing_mode = Column(String(16), nullable=False, default="usage", server_default="usage")  # usage | flat | local
    # "manual" = entered by an admin; anything else names the catalog it came
    # from. A catalog sync never overwrites a manual row.
    source = Column(String(32), nullable=False, default="manual", server_default="manual")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class SearchProvider(Base):
    """A web search provider in the gateway's pool (app/services/search_service.py)."""
    __tablename__ = "search_providers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False)
    kind = Column(String(30), nullable=False)  # app/search_providers.py: ollama | searxng | brave
    base_url = Column(String(500), nullable=True)  # empty = the kind's default address
    api_key_encrypted = Column(Text, nullable=True)  # app/crypto.py; never returned by the API
    priority = Column(Integer, nullable=False, default=0, server_default="0")  # higher is asked first
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    # Quotas. The counters belong to the day / month named next to them and
    # start over when that changes.
    daily_cap = Column(Integer, nullable=True)
    monthly_cap = Column(Integer, nullable=True)
    usage_day = Column(String(10), nullable=True)  # YYYY-MM-DD (UTC)
    usage_day_count = Column(Integer, nullable=False, default=0, server_default="0")
    usage_month = Column(String(7), nullable=True)  # YYYY-MM (UTC)
    usage_month_count = Column(Integer, nullable=False, default=0, server_default="0")
    health_status = Column(String(20), nullable=False, default="unknown", server_default="unknown")
    last_error = Column(Text, nullable=True)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


class ModelPriceBinding(Base):
    """An admin's decision that a model on a node is charged at a given price."""
    __tablename__ = "model_price_bindings"
    __table_args__ = (
        UniqueConstraint("node_id", "model_name", name="uq_model_price_bindings_node_model"),
    )

    id = Column(Integer, primary_key=True, index=True)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    model_name = Column(String(255), nullable=False)  # lower-cased, as it is logged
    price_id = Column(Integer, ForeignKey("model_prices.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class UserLimit(Base):
    """User request and token limits"""
    __tablename__ = "user_limits"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    request_limit = Column(Integer, nullable=True)  # None for unlimited
    token_limit = Column(Integer, nullable=True)    # None for unlimited
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # Relationships
    user = relationship("User")
    
    def __repr__(self):
        return f"<UserLimit(user_id={self.user_id}, requests={self.request_limit}, tokens={self.token_limit})>"


# =============================================================================
# FRONTEND PANEL - NEW TABLES
# =============================================================================

class SystemConfig(Base):
    """System-wide key/value configuration"""
    __tablename__ = "system_config"
    
    key = Column(String(255), primary_key=True)
    value = Column(Text, nullable=False)
    description = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    def __repr__(self):
        return f"<SystemConfig(key='{self.key}', value='{self.value[:50]}...')>"


class ModelConfig(Base):
    """Model-specific configuration (tool filtering, param restrictions, rate limits)"""
    __tablename__ = "model_config"
    
    id = Column(Integer, primary_key=True, index=True)
    model_prefix = Column(String(255), unique=True, nullable=False, index=True)  # "minimax", "deepseek", etc.
    is_exact_match = Column(Boolean, default=False, nullable=False, server_default="false")
    
    
    # Tool filtering
    allowed_tools = Column(ARRAY(String), nullable=True)  # NULL = tüm tool'lar izinli
    
    # Parameter restrictions
    unsupported_params = Column(ARRAY(String), nullable=True)  # Kaldırılacak parametreler
    
    # Context settings
    default_context_length = Column(Integer, default=32768)
    max_context_length = Column(Integer, nullable=True)
    
    # Rate limiting
    requests_per_minute = Column(Integer, nullable=True)
    tokens_per_minute = Column(Integer, nullable=True)
    
    # Status
    is_active = Column(Boolean, default=True, nullable=False)
    maintenance_mode = Column(Boolean, default=False, nullable=False)
    
    # Metadata
    description = Column(Text, nullable=True)
    cost_multiplier = Column(Numeric(6, 2), default=1.0)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    def __repr__(self):
        return f"<ModelConfig(prefix='{self.model_prefix}', active={self.is_active})>"


class ToolSet(Base):
    """Pre-defined tool sets for easy assignment"""
    __tablename__ = "tool_sets"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False, index=True)  # "basic", "standard", "full"
    tools = Column(ARRAY(String), nullable=True)  # NULL = tüm tool'lar (full set)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    def __repr__(self):
        count = len(self.tools) if self.tools else "∞"
        return f"<ToolSet(name='{self.name}', tools={count})>"


class ModelFormatPattern(Base):
    """Custom format patterns for specific models (Kimi tool calls, etc.)"""
    __tablename__ = "model_format_patterns"
    
    id = Column(Integer, primary_key=True, index=True)
    model_prefix = Column(String(255), nullable=False, index=True)
    format_type = Column(String(50), nullable=False)  # 'custom_tool_call', 'reasoning_split', etc.
    pattern_config = Column(JSONB, nullable=False)  # Regex patterns and settings
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # Unique constraint: one pattern type per model prefix
    __table_args__ = (
        UniqueConstraint('model_prefix', 'format_type', name='uq_model_format'),
    )
    
    def __repr__(self):
        return f"<ModelFormatPattern(prefix='{self.model_prefix}', type='{self.format_type}')>"


class AuditLog(Base):
    """Admin action audit log"""
    __tablename__ = "audit_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    action = Column(String(100), nullable=False, index=True)  # "create_user", "update_config", etc.
    entity_type = Column(String(100), nullable=True)  # "user", "model_config", "system_config", etc.
    entity_id = Column(String(255), nullable=True)  # Affected entity identifier
    details = Column(JSONB, nullable=True)  # Action details (before/after values, etc.)
    admin_ip = Column(String(45), nullable=True)  # Admin's IP address
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    def __repr__(self):
        return f"<AuditLog(action='{self.action}', entity='{self.entity_type}:{self.entity_id}')>"


# =============================================================================
# LOAD BALANCING - OLLAMA NODES
# =============================================================================

class RoutingTrace(Base):
    """How one request to a flow group was routed (app/routing_trace.py).

    ``path`` lists the decisions in order; ``context`` is what the flow's
    rules saw. Rows are pruned after ``ROUTING_TRACE_RETENTION_DAYS``.
    """
    __tablename__ = "routing_traces"

    id = Column(Integer, primary_key=True, index=True)
    group_name = Column(String(255), nullable=False, index=True)
    strategy = Column(String(50), nullable=False)
    username = Column(String(255), nullable=True)
    status_code = Column(Integer, nullable=True)
    outcome = Column(String(20), nullable=False)  # 'ok' | 'error'
    selected_model = Column(String(255), nullable=True)  # the last member tried
    attempts = Column(Integer, nullable=False, default=0, server_default='0')
    duration_ms = Column(Integer, nullable=True)
    context = Column(JSONB, nullable=True)
    path = Column(JSONB, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)

    def __repr__(self):
        return f"<RoutingTrace(group='{self.group_name}', outcome='{self.outcome}', model='{self.selected_model}')>"


class Credential(Base):
    """A reusable, encrypted provider credential that nodes can point at.

    ``secret_encrypted`` holds a Fernet token of a JSON dict (app/crypto.py);
    its fields depend on the service (app/ai_services.py). The plaintext is
    never stored and never returned by the admin API.
    """
    __tablename__ = "credentials"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    slug = Column(String(60), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    service_key = Column(String(50), nullable=False, index=True)  # AI-service catalog key
    secret_encrypted = Column(Text, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, server_default='true')  # False = nodes using it stop serving
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    nodes = relationship("OllamaNode", back_populates="credential")

    def __repr__(self):
        return f"<Credential(slug='{self.slug}', service='{self.service_key}')>"


class OllamaNode(Base):
    """Ollama server node for load balancing"""
    __tablename__ = "nodes"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False, index=True)  # "main-server", "backup-1"
    base_url = Column(String(500), nullable=False)  # "http://194.87.188.8:11434"
    api_key = Column(String(2000), nullable=True)  # Optional auth header (JWT tokens can be very long)
    priority = Column(Integer, default=0)  # Higher = preferred (fallback order)
    weight = Column(Integer, default=100)  # Load balancing weight
    is_active = Column(Boolean, default=True, nullable=False)
    node_type = Column(String(50), default='ollama', nullable=False)  # 'ollama', 'vllm', 'openai', 'antigravity', 'bedrock', 'cursor'
    warmup_enabled = Column(Boolean, default=True, nullable=False, server_default='true')  # Enable model warmup for this node
    auto_sync_enabled = Column(Boolean, default=True, nullable=False, server_default='true')  # Include in background model discovery sync
    code = Column(String(30), unique=True, nullable=True, index=True)  # Short routing code e.g. "trmix", "us-east-1"
    health_check_url = Column(String(500), nullable=True)  # Custom health check endpoint
    headers = Column(JSONB, nullable=True)  # Custom HTTP headers as {"X-Custom": "value"}
    oauth_tokens = Column(JSONB, nullable=True)  # Google OAuth tokens {"access_token": "...", "refresh_token": "...", "expires_in": 3600}
    project_id = Column(String(100), nullable=True)  # Google cloudaicompanionProject ID
    aws_secret_key = Column(String(2000), nullable=True)  # AWS Secret Access Key for Bedrock (IAM mode)
    aws_region = Column(String(50), nullable=True)  # AWS Region for Bedrock (e.g. us-east-1)
    aws_session_token = Column(String(4000), nullable=True)  # AWS Session Token (optional, for STS temp creds)
    bedrock_auth_mode = Column(String(20), nullable=True)  # 'iam' | 'api_key'
    scoped_models = Column(Boolean, default=False, nullable=True, server_default='false')  # If True, models only accessible via node:code:model prefix
    auto_cookie_refresh = Column(Boolean, default=False, nullable=False, server_default='false')  # Auto-capture WAF challenge cookies
    service_key = Column(String(50), nullable=True)  # AI-service catalog key (app/ai_services.py); NULL = not specified
    credential_id = Column(Integer, ForeignKey("credentials.id"), nullable=True, index=True)  # Vault credential; NULL = secrets live on this row
    last_health_check = Column(DateTime(timezone=True), nullable=True)
    health_status = Column(String(50), default='unknown')  # 'healthy', 'unhealthy', 'unknown'
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # Relationships
    node_models = relationship("NodeModel", back_populates="node", cascade="all, delete-orphan")
    load_metrics = relationship("NodeLoadMetric", back_populates="node", cascade="all, delete-orphan")
    # Loaded with every node query: resolving a node's secrets must never
    # trigger a lazy load (which fails outside the async greenlet).
    credential = relationship("Credential", back_populates="nodes", lazy="selectin")
    
    def __repr__(self):
        return f"<OllamaNode(name='{self.name}', url='{self.base_url}', status='{self.health_status}')>"


class NodeModel(Base):
    """Models available on each node (auto-discovered from /api/tags)"""
    __tablename__ = "node_models"
    
    id = Column(Integer, primary_key=True, index=True)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False, index=True)
    model_name = Column(String(255), nullable=False, index=True)  # Real model name (glm-5:cloud)
    model_size = Column(BigInteger, nullable=True)  # Model size in bytes
    model_family = Column(String(100), nullable=True)  # "glm", "qwen", "llama"
    model_capabilities = Column(JSONB, nullable=True)  # raw details as the node listed them
    # Normalised metadata collected at sync time (app/model_metadata.py). For a
    # model without a mapping these are the only source of its context window
    # and capabilities.
    context_length = Column(Integer, nullable=True)  # tokens
    capabilities = Column(ARRAY(String), nullable=True)  # ["completion", "tools", "vision", ...]
    metadata_locked = Column(Boolean, default=False, nullable=False, server_default='false')  # set by hand: sync leaves it alone
    digest = Column('model_digest', String(255), nullable=True)  # Model digest/SHA (DB: model_digest)
    modified_at = Column(DateTime(timezone=True), nullable=True)  # Last modified from Ollama
    last_seen = Column(DateTime(timezone=True), server_default=func.now())  # When last detected
    is_available = Column(Boolean, default=True, nullable=False)  # Manual override
    
    # Relationships
    node = relationship("OllamaNode", back_populates="node_models")
    
    # Unique constraint: one model per node
    __table_args__ = (
        UniqueConstraint('node_id', 'model_name', name='uq_node_model_name'),
    )
    
    def __repr__(self):
        return f"<NodeModel(node_id={self.node_id}, model='{self.model_name}', available={self.is_available})>"


class NodeLoadMetric(Base):
    """Node load tracking metrics"""
    __tablename__ = "node_load_metrics"
    
    id = Column(Integer, primary_key=True, index=True)
    node_id = Column(Integer, ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False, index=True)
    active_requests = Column(Integer, default=0, nullable=False)
    total_requests_today = Column(Integer, default=0, nullable=False)
    avg_response_time_ms = Column(Integer, nullable=True)  # sum_response_time_ms // total_requests
    last_5_min_requests = Column(Integer, default=0, nullable=False)  # Rate limiting
    # Lifetime counters, updated once per upstream attempt (record_request).
    total_requests = Column(BigInteger, default=0, server_default="0", nullable=False)
    sum_response_time_ms = Column(BigInteger, default=0, server_default="0", nullable=False)
    error_count = Column(BigInteger, default=0, server_default="0", nullable=False)
    last_request_at = Column(DateTime(timezone=True), nullable=True)
    cpu_usage = Column(Numeric(5, 2), nullable=True)  # CPU percentage
    memory_usage = Column(Numeric(5, 2), nullable=True)  # Memory percentage
    recorded_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    
    # Relationships
    node = relationship("OllamaNode", back_populates="load_metrics")
    
    def __repr__(self):
        return f"<NodeLoadMetric(node_id={self.node_id}, active={self.active_requests}, avg_ms={self.avg_response_time_ms})>"


class ModelRoutingRule(Base):
    """Manual routing rules for specific models (optional override)"""
    __tablename__ = "model_routing_rules"

    id = Column(Integer, primary_key=True, index=True)
    model_pattern = Column(String(255), nullable=False, index=True)  # "glm-*" or "qwen3-coder:*"
    preferred_node_id = Column(Integer, ForeignKey("nodes.id", ondelete="SET NULL"), nullable=True)
    fallback_node_ids = Column(ARRAY(Integer), nullable=True)  # [2, 3] - fallback order
    load_balance_strategy = Column(String(50), default='least_loaded')  # 'round_robin', 'weighted', 'least_loaded'
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    preferred_node = relationship("OllamaNode", foreign_keys=[preferred_node_id])

    def __repr__(self):
        return f"<ModelRoutingRule(pattern='{self.model_pattern}', strategy='{self.load_balance_strategy}')>"


# =============================================================================
# MODEL GROUPS - DYNAMIC MODEL SELECTION
# =============================================================================

class ModelGroup(Base):
    """Model group for dynamic model selection with fallback chain"""
    __tablename__ = "model_groups"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    strategy = Column(String(50), default='round_robin', nullable=False)  # 'round_robin', 'weighted', 'priority'
    is_active = Column(Boolean, default=True, nullable=False)
    list_in_catalog = Column(Boolean, default=False, nullable=False, server_default='false')
    priority = Column(Integer, default=0, nullable=False, server_default='0')
    # Overrides proxy.py's DEFAULT_MAX_FAILOVER_RETRIES for requests routed through
    # this group. NULL (or <=0) means "use the global default".
    max_failover_retries = Column(Integer, nullable=True)
    # Fail cache: when enabled, a node that fails a group member with a
    # retryable error is remembered in Redis for `fail_cache_ttl` seconds and
    # skipped for that member meanwhile, instead of being retried per request.
    fail_cache_enabled = Column(Boolean, default=False, nullable=False, server_default='false')
    fail_cache_ttl = Column(Integer, default=600, nullable=False, server_default='600')  # seconds
    # The graph used by the 'flow' strategy (app/flow_schema.py). May hold an
    # unfinished flow while the group still uses another strategy.
    flow_config = Column(JSONB, nullable=True)
    # The 'auto' strategy (app/auto_model.py): ordered rules, and two limits.
    auto_rules = Column(JSONB, nullable=True)
    auto_max_input_tokens = Column(Integer, nullable=True)  # ceiling on one request's estimated input
    auto_daily_request_cap = Column(Integer, nullable=True)  # requests per user per day
    # Routing by what a request is about (content / semantic routers of the
    # flow, app/content_routing.py): the categories a request can fall into,
    # [{"name", "description"}], and the model that names one.
    content_categories = Column(JSONB, nullable=True)
    router_model = Column(String(255), nullable=True)
    # Response cache (app/response_cache.py). The master switch is a system
    # setting; a group takes part only when this is true. "isolated" keeps
    # every user's answers to themselves, "global" shares them.
    cache_enabled = Column(Boolean, nullable=True)
    cache_scope = Column(String(16), nullable=False, default="isolated", server_default="isolated")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    members = relationship("ModelGroupMember", back_populates="group", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<ModelGroup(name='{self.name}', strategy='{self.strategy}', active={self.is_active})>"


class ModelGroupMember(Base):
    """Member model within a model group"""
    __tablename__ = "model_group_members"

    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("model_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    model_display_name = Column(String(255), nullable=False, index=True)  # References ModelMapping.display_name
    capability_tags = Column(ARRAY(String), nullable=True)  # ["vision", "code", "reasoning"]
    weight = Column(Integer, default=1, nullable=False)  # For weighted strategy
    priority = Column(Integer, default=0, nullable=False)  # For priority strategy (lower = higher priority)
    is_fallback = Column(Boolean, default=False, nullable=False)
    is_fallback_413 = Column(Boolean, default=False, nullable=False)  # If true: use this member as 413 fallback for the group
    is_metadata_source = Column(Boolean, default=False, nullable=False)  # If true: group's model-list entry inherits this member's metadata (details/size/context)
    # If true: this member is chosen first for requests that carry images,
    # before other members that are merely tagged "vision".
    is_vision_source = Column(Boolean, default=False, nullable=False, server_default='false')
    # Price per million tokens, for a flow's cost-based score router. NULL = unknown.
    cost_per_1m = Column(Float, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)

    # Relationships
    group = relationship("ModelGroup", back_populates="members")
    preferred_nodes = relationship(
        "OllamaNode",
        secondary=model_group_member_nodes,
        order_by=model_group_member_nodes.c.priority.desc(),
    )

    # Unique constraint: one model per group
    __table_args__ = (
        UniqueConstraint('group_id', 'model_display_name', name='uq_group_model'),
    )

    def __repr__(self):
        return f"<ModelGroupMember(group_id={self.group_id}, model='{self.model_display_name}', priority={self.priority}, fallback={self.is_fallback})>"


class SystemPrompt(Base):
    """
    Admin-defined system prompt injected transparently into matching requests.

    scope_type identifies which dimension the prompt targets and scope_value is
    the matching key for that dimension:
      - 'user'    -> User.username (top of the injection hierarchy)
      - 'mapping' -> ModelMapping.display_name
      - 'model'   -> real model name (ModelMapping.real_name / raw model name)
      - 'group'   -> ModelGroup.name
      - 'node'    -> OllamaNode.name / code / str(id)

    On each text-generation request every matching prompt is stacked (see
    system_prompt_service) and merged into the request's system message.
    """
    __tablename__ = "system_prompts"

    id = Column(Integer, primary_key=True, index=True)
    scope_type = Column(String(20), nullable=False, index=True)  # 'user' | 'model' | 'mapping' | 'node' | 'group'
    scope_value = Column(String(255), nullable=False, index=True)
    prompt = Column(Text, nullable=False)
    priority = Column(Integer, default=0, nullable=False, server_default='0')  # higher = applied earlier
    is_active = Column(Boolean, default=True, nullable=False, server_default='true')
    description = Column(Text, nullable=True)  # admin note (optional)
    # A second filter on top of the scope match (app/services/prompt_conditions.py).
    # NULL = the prompt always applies.
    conditions = Column(JSONB, nullable=True)
    # Number of the current content version; its history is in system_prompt_versions.
    version = Column(Integer, default=1, nullable=False, server_default='1')
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Multiple prompts per (scope_type, scope_value) are allowed; they stack in
    # priority order (drag-and-drop reorder assigns distinct priorities).

    def __repr__(self):
        return f"<SystemPrompt(scope={self.scope_type}:{self.scope_value}, priority={self.priority}, active={self.is_active})>"


class SystemPromptVersion(Base):
    """A snapshot of a system prompt, taken every time its content changes.

    The newest snapshot is always the live state, so the history can be read
    and any earlier version restored. ``is_active`` and ``priority`` are
    recorded for reference but changing them alone creates no version.
    """
    __tablename__ = "system_prompt_versions"

    id = Column(Integer, primary_key=True, index=True)
    prompt_id = Column(Integer, ForeignKey("system_prompts.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    scope_type = Column(String(20), nullable=False)
    scope_value = Column(String(255), nullable=False)
    prompt = Column(Text, nullable=False)
    priority = Column(Integer, nullable=False, default=0, server_default='0')
    description = Column(Text, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default='true')
    conditions = Column(JSONB, nullable=True)
    change_note = Column(String(255), nullable=True)  # "created", "restored from v3", ...
    created_by = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint('prompt_id', 'version', name='uq_system_prompt_versions_prompt_version'),
    )

    def __repr__(self):
        return f"<SystemPromptVersion(prompt_id={self.prompt_id}, version={self.version})>"

