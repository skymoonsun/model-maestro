"""Refreshing a WAF cookie must not write secrets to the log.

Bug: after capturing a challenge cookie the handler logged the full updated
header dict at INFO — including the node's own auth headers — plus the raw
Set-Cookie value and the parsed cookie.
"""

import logging

import httpx
import pytest

from app import waf_cookie_handler as waf

API_KEY = "sk-node-secret-123"
COOKIE_VALUE = "acw_tc=0a47308517secretcookievalue"


@pytest.fixture
def challenge_transport(monkeypatch):
    def handler(request):
        return httpx.Response(403, headers={"set-cookie": f"{COOKIE_VALUE}; Path=/; HttpOnly"})

    real_client = httpx.AsyncClient

    def client_with_mock_transport(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(waf.httpx, "AsyncClient", client_with_mock_transport)


@pytest.mark.asyncio
async def test_cookie_is_captured_and_merged_into_headers(challenge_transport):
    ok, headers, error = await waf.refresh_waf_cookie(
        "https://node.example.com", existing_headers={"X-Api-Key": API_KEY}
    )

    assert (ok, error) == (True, None)
    assert headers == {"X-Api-Key": API_KEY, "Cookie": COOKIE_VALUE}


@pytest.mark.asyncio
async def test_refresh_logs_neither_header_values_nor_the_cookie(challenge_transport, caplog):
    caplog.set_level(logging.DEBUG, logger=waf.logger.name)

    await waf.refresh_waf_cookie(
        "https://node.example.com", existing_headers={"X-Api-Key": API_KEY}
    )

    assert API_KEY not in caplog.text
    assert "secretcookievalue" not in caplog.text
    # The log still says what happened and which headers were touched.
    assert "Captured new cookie" in caplog.text
    assert "X-Api-Key" in caplog.text
