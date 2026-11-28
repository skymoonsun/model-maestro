"""The AI-service catalog: which providers exist and what a credential for each holds."""

import pytest

from app.ai_services import AI_SERVICES, get_service, list_services, validate_secret
from app.upstream_urls import compose_upstream_url

_NODE_TYPES = {"ollama", "vllm", "openai", "antigravity", "bedrock", "cursor"}


def test_known_service_carries_its_node_type_and_api_root():
    service = get_service("openai")

    assert service.node_type == "openai"
    assert service.default_base_url == "https://api.openai.com/v1"
    assert [f.name for f in service.credential_fields] == ["api_key"]


def test_unknown_service_is_none():
    assert get_service("no-such-service") is None


def test_every_service_maps_to_a_node_type_the_gateway_has():
    assert {s.node_type for s in list_services()} <= _NODE_TYPES


def test_self_hosted_vllm_keeps_its_own_node_type():
    assert get_service("vllm").node_type == "vllm"


def test_each_key_is_listed_once_under_its_own_name():
    assert all(key == service.key for key, service in AI_SERVICES.items())


@pytest.mark.parametrize(
    "service", [s for s in list_services() if s.node_type == "openai" and s.default_base_url],
    ids=lambda s: s.key,
)
def test_default_base_url_is_an_api_root(service):
    url = compose_upstream_url(service.default_base_url, "/v1/chat/completions", "openai")

    assert url == service.default_base_url.rstrip("/") + "/chat/completions"


def test_anthropic_authenticates_with_x_api_key():
    assert get_service("anthropic").auth_style == "x-api-key"
    assert get_service("openai").auth_style == "bearer"


def test_secret_with_the_required_field_is_accepted():
    validate_secret("openai", {"api_key": "sk-x"})


def test_optional_key_may_be_left_out():
    validate_secret("ollama", {})


def test_missing_required_field_is_rejected():
    with pytest.raises(ValueError, match="api_key"):
        validate_secret("openai", {})


def test_field_the_service_does_not_have_is_rejected():
    with pytest.raises(ValueError, match="region"):
        validate_secret("openai", {"api_key": "sk-x", "region": "us-east-1"})


def test_secret_for_an_unknown_service_is_rejected():
    with pytest.raises(ValueError, match="Unknown AI service"):
        validate_secret("no-such-service", {"api_key": "x"})


def test_bedrock_accepts_iam_keys():
    validate_secret("bedrock", {
        "access_key_id": "AKIA", "secret_access_key": "shh", "region": "us-east-1",
    })


def test_bedrock_accepts_a_bedrock_api_key():
    validate_secret("bedrock", {"api_key": "bedrock-key", "region": "eu-west-1"})


@pytest.mark.parametrize("secret", [
    {"region": "us-east-1"},
    {"access_key_id": "AKIA", "region": "us-east-1"},
    {"secret_access_key": "shh", "region": "us-east-1"},
    {"api_key": "k", "access_key_id": "AKIA", "secret_access_key": "shh", "region": "us-east-1"},
    {"access_key_id": "AKIA", "secret_access_key": "shh"},
], ids=["no-auth", "half-iam-id", "half-iam-secret", "both-modes", "no-region"])
def test_bedrock_rejects_an_incomplete_or_ambiguous_secret(secret):
    with pytest.raises(ValueError):
        validate_secret("bedrock", secret)


def test_antigravity_has_no_typed_fields_because_it_signs_in_with_oauth():
    assert get_service("antigravity").credential_fields == []
