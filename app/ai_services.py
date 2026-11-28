"""Static catalog of the AI services a node or a credential can belong to.

One entry says which node type speaks to the service, where its API lives by
default, how it authenticates, and which fields a stored credential for it
holds. The catalog is code, not data: it is versioned with the gateway and
served read-only to the admin UI.

``default_base_url`` follows the rule of the node type (app/upstream_urls.py):
for an ``openai`` service it is the provider's API ROOT, version segment
included.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional


@dataclass(frozen=True)
class CredentialField:
    """One field of a service's stored secret."""

    name: str
    label: str
    type: str = "password"  # "password" (a secret) | "text"
    required: bool = True


@dataclass(frozen=True)
class AIService:
    """A provider the gateway knows how to reach."""

    key: str
    label: str
    node_type: str
    default_base_url: Optional[str]
    supports_custom_host: bool
    credential_fields: List[CredentialField] = field(default_factory=list)
    # How the key is sent on the generic HTTP path: "bearer" (Authorization)
    # or "x-api-key" (Anthropic: x-api-key + anthropic-version headers).
    auth_style: str = "bearer"
    category: str = "chat"  # "chat" | "embeddings" | "image"
    popular: bool = False


_API_KEY = [CredentialField("api_key", "API Key")]
_API_KEY_OPTIONAL = [CredentialField("api_key", "API Key", required=False)]


def _openai_compat(
    key: str,
    label: str,
    base_url: Optional[str],
    *,
    category: str = "chat",
    popular: bool = False,
    credential_fields: Optional[List[CredentialField]] = None,
    auth_style: str = "bearer",
) -> AIService:
    return AIService(
        key, label, "openai", base_url, True,
        credential_fields if credential_fields is not None else _API_KEY,
        auth_style=auth_style, category=category, popular=popular,
    )


AI_SERVICES: Dict[str, AIService] = {s.key: s for s in [
    _openai_compat("openai", "OpenAI", "https://api.openai.com/v1", popular=True),
    _openai_compat("anthropic", "Anthropic", "https://api.anthropic.com/v1", popular=True, auth_style="x-api-key"),
    _openai_compat("google", "Google Gemini",
                   "https://generativelanguage.googleapis.com/v1beta/openai", popular=True),
    _openai_compat("groq", "Groq", "https://api.groq.com/openai/v1", popular=True),
    _openai_compat("mistral", "Mistral", "https://api.mistral.ai/v1", popular=True),
    _openai_compat("deepseek", "DeepSeek", "https://api.deepseek.com/v1", popular=True),
    _openai_compat("xai", "xAI (Grok)", "https://api.x.ai/v1", popular=True),
    _openai_compat("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", popular=True),
    _openai_compat("together", "Together AI", "https://api.together.xyz/v1"),
    _openai_compat("fireworks", "Fireworks", "https://api.fireworks.ai/inference/v1"),

    # Bedrock has two auth modes, checked in validate_secret: IAM
    # (access_key_id + secret_access_key, optional session_token) or a Bedrock
    # API key. Hence no single field is required except the region.
    AIService("bedrock", "AWS Bedrock", "bedrock", None, False, [
        CredentialField("api_key", "Bedrock API Key", required=False),
        CredentialField("access_key_id", "Access Key ID", required=False),
        CredentialField("secret_access_key", "Secret Access Key", required=False),
        CredentialField("region", "Region", type="text"),
        CredentialField("session_token", "Session Token", required=False),
    ]),
    AIService("ollama", "Ollama", "ollama", "http://localhost:11434", True, _API_KEY_OPTIONAL),
    AIService("vllm", "vLLM (self-hosted)", "vllm", None, True, _API_KEY_OPTIONAL),
    # Signs in with Google OAuth; the tokens are written by the OAuth flow,
    # so there is nothing to type in.
    AIService("antigravity", "Antigravity", "antigravity", None, False, []),
    AIService("cursor", "Cursor AI", "cursor", None, False, _API_KEY),
    AIService("custom", "Custom (OpenAI-compatible)", "openai", None, True, _API_KEY_OPTIONAL),

    _openai_compat("azure_openai", "Azure OpenAI", None, popular=True),
    _openai_compat("cerebras", "Cerebras", "https://api.cerebras.ai/v1", popular=True),
    _openai_compat("vertex_ai", "Vertex AI", None, popular=True),
    _openai_compat("cohere", "Cohere", "https://api.cohere.ai/compatibility/v1"),
    _openai_compat("perplexity", "Perplexity AI", "https://api.perplexity.ai", popular=True),
    _openai_compat("ai21", "AI21", "https://api.ai21.com/studio/v1"),
    _openai_compat("anyscale", "Anyscale", "https://api.endpoints.anyscale.com/v1"),
    _openai_compat("dashscope", "Dashscope (Qwen)",
                   "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", popular=True),
    _openai_compat("deepbricks", "Deepbricks", "https://api.deepbricks.ai/v1"),
    _openai_compat("deepinfra", "DeepInfra", "https://api.deepinfra.com/v1/openai", popular=True),
    _openai_compat("featherless", "Featherless AI", "https://api.featherless.ai/v1"),
    _openai_compat("github_models", "GitHub Models", "https://models.github.ai/inference", popular=True),
    _openai_compat("jina", "Jina AI", "https://api.jina.ai/v1", category="embeddings"),
    _openai_compat("lambda", "Lambda", "https://api.lambda.ai/v1"),
    _openai_compat("lemonfox", "Lemonfox AI", "https://api.lemonfox.ai/v1"),
    _openai_compat("lepton", "Lepton AI", None),
    _openai_compat("lingyi", "Lingyi (01.ai)", "https://api.lingyiwanwu.com/v1"),
    _openai_compat("localai", "LocalAI", "http://localhost:8080/v1", credential_fields=_API_KEY_OPTIONAL),
    _openai_compat("monsterapi", "MonsterAPI", "https://llm.monsterapi.ai/v1"),
    _openai_compat("moonshot", "Moonshot (Kimi)", "https://api.moonshot.ai/v1", popular=True),
    _openai_compat("ncompass", "nCompass", "https://api.ncompass.tech/v1"),
    _openai_compat("nebius", "Nebius", "https://api.studio.nebius.ai/v1"),
    _openai_compat("nomic", "Nomic AI", "https://api-atlas.nomic.ai/v1", category="embeddings"),
    _openai_compat("nscale", "Nscale", "https://inference.api.nscale.com/v1"),
    _openai_compat("predibase", "Predibase", None),
    _openai_compat("siliconflow", "SiliconFlow", "https://api.siliconflow.cn/v1", popular=True),
    _openai_compat("snowflake", "Snowflake Cortex", None),
    _openai_compat("stability", "Stability AI", "https://api.stability.ai/v2beta", category="image"),
    _openai_compat("triton", "Triton", None, credential_fields=_API_KEY_OPTIONAL),
    _openai_compat("upstage", "Upstage", "https://api.upstage.ai/v1"),
    _openai_compat("voyage", "Voyage AI", "https://api.voyageai.com/v1", category="embeddings"),
    _openai_compat("workers_ai", "Workers AI", None),
    _openai_compat("zhipuai", "ZhipuAI (GLM)", "https://open.bigmodel.cn/api/paas/v4", popular=True),
    _openai_compat("zai", "Z AI", "https://api.z.ai/api/paas/v4", popular=True),
]}


def get_service(key: Optional[str]) -> Optional[AIService]:
    """The catalog entry for ``key``, or ``None`` when there is none."""
    if not isinstance(key, str):
        return None
    return AI_SERVICES.get(key)


def list_services() -> List[AIService]:
    """Every catalog entry, in catalog order."""
    return list(AI_SERVICES.values())


def service_to_dict(service: AIService) -> Dict[str, Any]:
    """A catalog entry as plain data for the admin API."""
    return {
        "key": service.key,
        "label": service.label,
        "node_type": service.node_type,
        "default_base_url": service.default_base_url,
        "supports_custom_host": service.supports_custom_host,
        "auth_style": service.auth_style,
        "category": service.category,
        "popular": service.popular,
        "credential_fields": [
            {"name": f.name, "label": f.label, "type": f.type, "required": f.required}
            for f in service.credential_fields
        ],
    }


def validate_secret(service_key: str, secret: Mapping[str, Any]) -> None:
    """Check a secret dict against the service's field schema.

    Raises:
        ValueError: unknown service, a field the service does not have, a
            missing required field, or a Bedrock secret that does not name
            exactly one auth mode.
    """
    service = get_service(service_key)
    if service is None:
        raise ValueError(f"Unknown AI service: {service_key}")
    allowed = {f.name for f in service.credential_fields}
    unknown = set(secret) - allowed
    if unknown:
        raise ValueError(f"Unknown secret fields for {service_key}: {sorted(unknown)}")
    missing = [f.name for f in service.credential_fields if f.required and not secret.get(f.name)]
    if missing:
        raise ValueError(f"Missing required secret fields for {service_key}: {missing}")

    if service_key == "bedrock":
        has_key = bool(secret.get("api_key"))
        has_id = bool(secret.get("access_key_id"))
        has_secret = bool(secret.get("secret_access_key"))
        if has_id != has_secret:
            raise ValueError("Bedrock IAM mode requires both access_key_id and secret_access_key")
        if has_key and has_id:
            raise ValueError(
                "Bedrock: provide either api_key OR access_key_id/secret_access_key, not both"
            )
        if not has_key and not has_id:
            raise ValueError(
                "Bedrock requires either api_key (Bedrock API Key) or "
                "access_key_id + secret_access_key (IAM)"
            )
