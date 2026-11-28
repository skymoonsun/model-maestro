"""Deactivating a user must drop their cached token.

Bug: ``get_current_user`` trusts the Redis ``token:<jwt>`` entry without
re-checking ``is_active``. Deactivation cleared the access/limit caches but
not that entry, so a deactivated user's token kept working until the cache
entry expired.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.redis as redis_mod
import app.user_manager as um


class _ACM:
    async def __aenter__(self):
        return MagicMock()

    async def __aexit__(self, *exc):
        return False


async def _deleted_keys(repo, is_active):
    redis = MagicMock()
    redis.delete = AsyncMock()
    with patch.object(um, "async_session_maker", MagicMock(return_value=_ACM())), \
            patch.object(um, "UserRepository", MagicMock(return_value=repo)), \
            patch.object(redis_mod, "redis_manager", redis):
        result = await um.UserManager().set_user_active("ayse", is_active)
    return result, [call.args[0] for call in redis.delete.await_args_list]


@pytest.mark.asyncio
async def test_deactivating_a_user_drops_their_cached_token():
    repo = MagicMock()
    repo.set_active = AsyncMock(return_value=True)
    repo.get_by_username_any = AsyncMock(return_value=SimpleNamespace(token="tok-ayse"))

    result, deleted = await _deleted_keys(repo, is_active=False)

    assert result is True
    assert "token:tok-ayse" in deleted


@pytest.mark.asyncio
async def test_unknown_user_touches_no_cache():
    repo = MagicMock()
    repo.set_active = AsyncMock(return_value=False)
    repo.get_by_username_any = AsyncMock(return_value=None)

    result, deleted = await _deleted_keys(repo, is_active=False)

    assert result is False
    assert deleted == []
