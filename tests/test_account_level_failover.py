"""Account-level failures (credit / quota / billing) trigger group failover.

Bug: when a provider account runs out of credit it usually answers 400, 401
or 403 (Anthropic: 400 "Your credit balance is too low..."), or 402. Group
failover only ran on 404/408/413/429/5xx, so the request never moved on to
the next member and the client got the provider's billing error — although
nothing was wrong with the request itself.

Also: when a node points at another gateway, the error arrived wrapped
(``Ollama error: {"detail":"Ollama error: ..."}``); the message is unwrapped.
"""

import json

import pytest

from app import proxy
from app.services import attempt_trail as at

ANTHROPIC_CREDIT = ("Your credit balance is too low to access the Anthropic API. "
                    "Please go to Plans & Billing to upgrade or purchase credits.")


@pytest.fixture(autouse=True)
def _isolated_trail():
    t1, t2 = at._trail_ctx.set(None), at._names_ctx.set(None)
    yield
    at._trail_ctx.reset(t1)
    at._names_ctx.reset(t2)


@pytest.mark.parametrize("status,detail,expected", [
    (400, ANTHROPIC_CREDIT, True),
    (429, "You exceeded your current quota, please check your plan and billing details.", False),  # 429 already fails over
    (403, "insufficient_quota", True),
    (402, "anything", True),
    (402, None, True),
    (400, "Insufficient credits. This account never purchased credits.", True),
    (400, "messages: field required", False),  # a genuinely bad request
    (400, None, False),
    (500, ANTHROPIC_CREDIT, False),  # 5xx fails over on its own
])
def test_account_level_classification(status, detail, expected):
    assert at.is_account_level_failure(status, detail) is expected


def test_last_failure_is_account_level_follows_the_latest_attempt():
    at.start()
    at.record_upstream("claude-sonnet-5-5", "https://api.anthropic.com/v1", 400, ANTHROPIC_CREDIT)
    assert at.last_failure_is_account_level()

    at.record_upstream("claude-sonnet-5-5", "https://other/v1", 400, "messages: field required")
    assert not at.last_failure_is_account_level()


@pytest.fixture
def group_proxy(monkeypatch):
    monkeypatch.setattr(proxy.model_group_manager, "get_max_failover_retries", lambda g, d: 3)
    return proxy.OllamaProxy()


def test_account_level_400_triggers_group_failover(group_proxy):
    at.start()
    at.record_upstream("claude-sonnet-5-5", "https://api.anthropic.com/v1", 400, ANTHROPIC_CREDIT)

    assert group_proxy._should_model_group_failover(400, "hermes-dev", 0)


def test_a_bad_request_400_still_does_not_fail_over(group_proxy):
    at.start()
    at.record_upstream("claude-sonnet-5-5", "https://api.anthropic.com/v1", 400, "messages: field required")

    assert not group_proxy._should_model_group_failover(400, "hermes-dev", 0)


def test_payment_required_fails_over_on_both_levels(group_proxy):
    assert group_proxy._should_model_group_failover(402, "hermes-dev", 0)
    assert 402 in group_proxy.NODE_RETRYABLE_STATUS_CODES


def test_account_level_failure_respects_the_retry_budget(group_proxy):
    at.start()
    at.record_upstream("claude-sonnet-5-5", "https://api.anthropic.com/v1", 400, ANTHROPIC_CREDIT)

    assert not group_proxy._should_model_group_failover(400, "hermes-dev", 3)
    assert not group_proxy._should_model_group_failover(400, None, 0)


def test_upstream_error_is_recorded_on_the_trail(group_proxy):
    at.start()
    at.note_node("https://api.anthropic.com/v1", "Claude API")

    group_proxy._short_upstream_error(
        "Ollama", 400, "https://api.anthropic.com/v1", "claude-sonnet-5-5", ANTHROPIC_CREDIT,
    )

    [entry] = at.entries()
    assert entry["where"] == "Claude API"
    assert entry["status"] == 400
    assert entry["account_level"] is True


@pytest.mark.parametrize("body,expected", [
    (json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": ANTHROPIC_CREDIT}}),
     ANTHROPIC_CREDIT),
    (json.dumps({"error": "plain string error"}), "plain string error"),
    # The node points at another gateway: unwrap the nested prefixes.
    (json.dumps({"detail": "Ollama error: " + ANTHROPIC_CREDIT}), ANTHROPIC_CREDIT),
    (json.dumps({"detail": "Upstream error: Ollama error: boom"}), "boom"),
    ("not json at all", "not json at all"),
    (b'{"detail": "Ollama error: bytes body"}', "bytes body"),
    (None, ""),
])
def test_upstream_error_message_unwraps(body, expected):
    assert proxy._upstream_error_message(body) == expected
