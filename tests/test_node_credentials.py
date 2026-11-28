"""A node's secrets come from its vault credential, or from its own row when it has none."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.crypto import encrypt_secret
from app.node_credentials import (
    CredentialUnavailable,
    headers_to_persist,
    resolve_node_secrets,
    routing_node_dict,
    seal_routing_nodes,
    unseal_routing_nodes,
)


def _node(**kw):
    base = dict(
        id=1, name="n1", base_url=None, service_key=None, credential_id=None, credential=None,
        api_key=None, aws_secret_key=None, aws_region=None, aws_session_token=None,
        oauth_tokens=None, project_id=None, headers=None, node_type="openai",
        priority=0, weight=100, health_status="healthy", scoped_models=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _credential(service_key, secret, is_active=True, **kw):
    return SimpleNamespace(
        id=5, slug="cred", name="Cred", service_key=service_key,
        secret_encrypted=encrypt_secret(secret), is_active=is_active, **kw,
    )


# --- nodes without a credential keep working from their own columns ---------

def test_node_without_a_credential_uses_its_own_key():
    resolved = resolve_node_secrets(_node(api_key="sk-legacy", base_url="http://x/v1"))

    assert resolved.api_key == "sk-legacy"
    assert resolved.base_url == "http://x/v1"
    assert resolved.auth_headers is None


def test_node_without_a_credential_uses_its_own_aws_columns():
    node = _node(node_type="bedrock", api_key="AKIA-legacy", aws_secret_key="shh",
                 aws_region="ap-south-1", aws_session_token="tok")

    resolved = resolve_node_secrets(node)

    assert resolved.api_key == "AKIA-legacy"
    assert resolved.aws_secret_access_key == "shh"
    assert resolved.aws_region == "ap-south-1"
    assert resolved.aws_session_token == "tok"


def test_node_without_a_credential_uses_its_own_oauth_tokens():
    node = _node(node_type="antigravity", oauth_tokens={"access_token": "a"}, project_id="p1")

    resolved = resolve_node_secrets(node)

    assert resolved.oauth_tokens == {"access_token": "a"}
    assert resolved.project_id == "p1"


def test_mock_node_is_treated_as_having_no_credential():
    node = MagicMock()
    node.api_key = "sk-mock"

    assert resolve_node_secrets(node).api_key == "sk-mock"


# --- base url -----------------------------------------------------------------

def test_base_url_defaults_to_the_catalog_when_the_node_has_none():
    assert resolve_node_secrets(_node(service_key="openai")).base_url == "https://api.openai.com/v1"


def test_node_base_url_wins_over_the_catalog_default():
    resolved = resolve_node_secrets(_node(service_key="openai", base_url="http://custom/v1"))

    assert resolved.base_url == "http://custom/v1"


# --- credential-backed nodes --------------------------------------------------

def test_credential_key_replaces_the_key_on_the_node():
    node = _node(credential_id=5, credential=_credential("openai", {"api_key": "sk-cred"}),
                 api_key="sk-legacy")

    resolved = resolve_node_secrets(node)

    assert resolved.api_key == "sk-cred"
    assert resolved.auth_headers is None


def test_credential_passed_explicitly_is_used():
    node = _node(credential_id=5)

    resolved = resolve_node_secrets(node, _credential("openai", {"api_key": "sk-cred"}))

    assert resolved.api_key == "sk-cred"


def test_bedrock_iam_credential_fills_the_aws_slots():
    cred = _credential("bedrock", {
        "access_key_id": "AKIA", "secret_access_key": "shh",
        "region": "us-east-1", "session_token": "tok",
    })

    resolved = resolve_node_secrets(_node(node_type="bedrock", credential_id=5, credential=cred))

    assert resolved.api_key == "AKIA"
    assert resolved.aws_secret_access_key == "shh"
    assert resolved.aws_region == "us-east-1"
    assert resolved.aws_session_token == "tok"


def test_bedrock_api_key_credential_leaves_the_iam_secret_empty():
    cred = _credential("bedrock", {"api_key": "bedrock-key", "region": "eu-west-1"})

    resolved = resolve_node_secrets(_node(node_type="bedrock", credential_id=5, credential=cred))

    assert resolved.api_key == "bedrock-key"
    assert resolved.aws_secret_access_key is None
    assert resolved.aws_region == "eu-west-1"


def test_antigravity_credential_supplies_the_oauth_tokens():
    cred = _credential("antigravity", {
        "oauth_tokens": {"access_token": "a", "refresh_token": "r"},
        "project_id": "proj", "email": "someone@example.com",
    })

    resolved = resolve_node_secrets(_node(node_type="antigravity", credential_id=5, credential=cred))

    assert resolved.oauth_tokens == {"access_token": "a", "refresh_token": "r"}
    assert resolved.project_id == "proj"
    assert resolved.oauth_email == "someone@example.com"


def test_antigravity_project_falls_back_to_the_node():
    cred = _credential("antigravity", {"oauth_tokens": {"access_token": "a"}})
    node = _node(node_type="antigravity", credential_id=5, credential=cred, project_id="node-proj")

    assert resolve_node_secrets(node).project_id == "node-proj"


# --- services that do not authenticate with a bearer token --------------------

def test_anthropic_credential_becomes_x_api_key_headers():
    cred = _credential("anthropic", {"api_key": "sk-ant"})

    resolved = resolve_node_secrets(_node(credential_id=5, credential=cred))

    assert resolved.auth_headers == {"x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    assert resolved.bearer_key is None


def test_anthropic_node_with_its_own_key_also_gets_x_api_key_headers():
    resolved = resolve_node_secrets(_node(service_key="anthropic", api_key="sk-ant-legacy"))

    assert resolved.auth_headers == {"x-api-key": "sk-ant-legacy", "anthropic-version": "2023-06-01"}


def test_bearer_services_expose_the_key_as_bearer_key():
    resolved = resolve_node_secrets(_node(api_key="sk-x"))

    assert resolved.bearer_key == "sk-x"


def test_auth_headers_are_laid_over_the_node_headers():
    cred = _credential("anthropic", {"api_key": "sk-ant"})
    resolved = resolve_node_secrets(_node(credential_id=5, credential=cred))

    merged = resolved.headers_for({"X-Team": "a", "x-api-key": "stale"})

    assert merged == {"X-Team": "a", "x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}


def test_node_headers_pass_through_untouched_for_bearer_services():
    headers = {"X-Team": "a"}

    assert resolve_node_secrets(_node(api_key="k")).headers_for(headers) is headers


# --- a credential that cannot be used -----------------------------------------

def test_disabled_credential_makes_the_node_unusable():
    cred = _credential("openai", {"api_key": "sk-cred"}, is_active=False)

    with pytest.raises(CredentialUnavailable, match="disabled"):
        resolve_node_secrets(_node(credential_id=5, credential=cred, api_key="sk-legacy"))


def test_unreadable_secret_makes_the_node_unusable():
    cred = SimpleNamespace(id=5, slug="cred", service_key="openai",
                           secret_encrypted="not-a-token", is_active=True)

    with pytest.raises(CredentialUnavailable, match="decrypt"):
        resolve_node_secrets(_node(credential_id=5, credential=cred))


# --- the node as the load balancer sees it ------------------------------------

def test_routing_dict_of_a_plain_node_is_its_columns():
    node = _node(id=7, name="plain", base_url="http://o:11434", api_key="k", node_type="ollama",
                 headers={"X-A": "1"}, priority=3, weight=50)

    assert routing_node_dict(node) == {
        "node_id": 7, "node_name": "plain", "base_url": "http://o:11434", "api_key": "k",
        "node_type": "ollama", "priority": 3, "weight": 50, "health_status": "healthy",
        "headers": {"X-A": "1"}, "oauth_tokens": None, "project_id": None, "scoped_models": False,
    }


def test_routing_dict_carries_the_credential_key():
    node = _node(base_url="https://api.openai.com/v1", credential_id=5,
                 credential=_credential("openai", {"api_key": "sk-cred"}))

    assert routing_node_dict(node)["api_key"] == "sk-cred"


def test_routing_dict_sends_anthropic_keys_as_headers_only():
    node = _node(base_url="https://api.anthropic.com/v1", credential_id=5, headers={"X-A": "1"},
                 credential=_credential("anthropic", {"api_key": "sk-ant"}))

    routed = routing_node_dict(node)

    assert routed["api_key"] is None
    assert routed["headers"] == {"X-A": "1", "x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    assert node.headers == {"X-A": "1"}


# --- writing refreshed headers back -------------------------------------------

def test_injected_auth_headers_are_not_written_to_the_node():
    updated = {"Cookie": "waf=1", "x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}
    auth = {"x-api-key": "sk-ant", "anthropic-version": "2023-06-01"}

    assert headers_to_persist(updated, {"X-A": "1"}, auth) == {"Cookie": "waf=1"}


def test_a_header_the_node_already_had_keeps_its_stored_value():
    updated = {"Cookie": "waf=1", "x-api-key": "sk-from-credential"}
    auth = {"x-api-key": "sk-from-credential"}

    persisted = headers_to_persist(updated, {"X-Api-Key": "node-own"}, auth)

    assert persisted == {"Cookie": "waf=1", "X-Api-Key": "node-own"}


def test_headers_are_persisted_as_they_are_without_injected_auth():
    assert headers_to_persist({"Cookie": "waf=1"}, {"X-A": "1"}, None) == {"Cookie": "waf=1"}


def test_nothing_to_persist_when_no_headers_came_back():
    assert headers_to_persist(None, {"X-A": "1"}, {"x-api-key": "k"}) is None


# --- the shared cache never holds a secret in plaintext -----------------------

def test_cached_nodes_do_not_contain_secrets_in_plaintext():
    nodes = [{
        "node_id": 1, "base_url": "https://api.openai.com/v1", "api_key": "sk-very-secret",
        "headers": {"x-api-key": "hdr-secret"}, "oauth_tokens": {"access_token": "oauth-secret"},
    }]

    cached = seal_routing_nodes(nodes)

    assert "sk-very-secret" not in cached
    assert "hdr-secret" not in cached
    assert "oauth-secret" not in cached
    assert "https://api.openai.com/v1" in cached


def test_cached_nodes_come_back_unchanged():
    nodes = [
        {"node_id": 1, "base_url": "http://a", "api_key": "k", "headers": {"X": "1"},
         "oauth_tokens": None, "priority": 2},
        {"node_id": 2, "base_url": "http://b", "api_key": None, "headers": None,
         "oauth_tokens": None, "priority": 1},
    ]

    assert unseal_routing_nodes(seal_routing_nodes(nodes)) == nodes


def test_cache_entry_written_before_sealing_is_still_readable():
    plain = json.dumps([{"node_id": 1, "base_url": "http://a", "api_key": "k"}])

    assert unseal_routing_nodes(plain) == [{"node_id": 1, "base_url": "http://a", "api_key": "k"}]


def test_cache_entry_sealed_with_another_key_is_a_miss(monkeypatch):
    from app import crypto

    cached = seal_routing_nodes([{"node_id": 1, "api_key": "k"}])
    monkeypatch.setattr(
        crypto, "get_settings",
        lambda: SimpleNamespace(credential_encryption_key="rotated", jwt_secret_key="x"),
    )

    assert unseal_routing_nodes(cached) is None


# --- request headers for callers outside the proxy ----------------------------

def test_request_headers_carry_the_bearer_key_over_the_node_headers():
    from app.node_credentials import upstream_auth_headers

    assert upstream_auth_headers("sk-x", {"X-Team": "a"}) == {
        "X-Team": "a", "Authorization": "Bearer sk-x",
    }


def test_request_headers_without_a_bearer_key_are_just_the_node_headers():
    from app.node_credentials import upstream_auth_headers

    assert upstream_auth_headers(None, {"x-api-key": "sk-ant"}) == {"x-api-key": "sk-ant"}
    assert upstream_auth_headers(None, None) == {}
