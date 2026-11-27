"""Removing a user's limits must actually delete the row.

Bug: ``AsyncSession.delete`` is a coroutine; it was called without ``await``,
so the row was never marked for deletion and the limit silently stayed.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.repositories.user_limit_repository import UserLimitRepository


@pytest.mark.asyncio
async def test_remove_user_limit_awaits_the_delete():
    limit = object()
    session = MagicMock()
    session.delete = AsyncMock()
    repo = UserLimitRepository(session)
    repo.get_user_limit = AsyncMock(return_value=limit)

    assert await repo.remove_user_limit(7) is True

    session.delete.assert_awaited_once_with(limit)


@pytest.mark.asyncio
async def test_remove_user_limit_without_a_row_is_a_noop():
    session = MagicMock()
    session.delete = AsyncMock()
    repo = UserLimitRepository(session)
    repo.get_user_limit = AsyncMock(return_value=None)

    assert await repo.remove_user_limit(7) is False

    session.delete.assert_not_awaited()
