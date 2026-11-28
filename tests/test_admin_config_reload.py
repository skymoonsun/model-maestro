"""Changing a model config or tool set takes effect immediately.

Bug: the model-config and tool-set endpoints only called
``config_manager.invalidate()``. That marks the cache stale but does not
reload it, and nothing on the model-serving path calls ``ensure_loaded()`` —
so the running gateway kept using the old tool sets / model configs until
somebody happened to open the settings page.
"""

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.admin_config as admin_config


class _ACM:
    async def __aenter__(self):
        session = MagicMock()
        session.commit = AsyncMock()
        return session

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def calls(monkeypatch):
    order = []

    async def invalidate():
        order.append("invalidate")

    async def load_all():
        order.append("load_all")

    monkeypatch.setattr(admin_config.config_manager, "invalidate", invalidate)
    monkeypatch.setattr(admin_config.config_manager, "load_all", load_all)
    monkeypatch.setattr(admin_config, "async_session_maker", lambda: _ACM())
    monkeypatch.setattr(admin_config, "_audit_log", AsyncMock())
    return order


@pytest.mark.asyncio
async def test_deleting_a_model_config_reloads_the_running_config(calls, monkeypatch):
    repo = MagicMock()
    repo.delete_by_id = AsyncMock(return_value=True)
    monkeypatch.setattr(admin_config, "ModelConfigRepository", lambda session: repo)

    await admin_config.delete_model_config(7, request=None, admin="admin")

    assert calls == ["invalidate", "load_all"]


@pytest.mark.asyncio
async def test_deleting_a_tool_set_reloads_the_running_config(calls, monkeypatch):
    repo = MagicMock()
    repo.delete_by_id = AsyncMock(return_value=True)
    monkeypatch.setattr(admin_config, "ToolSetRepository", lambda session: repo)

    await admin_config.delete_tool_set(3, request=None, admin="admin")

    assert calls == ["invalidate", "load_all"]


def test_every_invalidate_in_the_admin_api_is_followed_by_a_reload():
    # Guards the endpoints not driven above (create / update), and new ones.
    lines = Path(admin_config.__file__).read_text().splitlines()
    not_reloaded = [
        number + 1
        for number, line in enumerate(lines)
        if re.search(r"await config_manager\.invalidate\(\)", line)
        and "config_manager.load_all()" not in (lines[number + 1] if number + 1 < len(lines) else "")
    ]

    assert not_reloaded == []
