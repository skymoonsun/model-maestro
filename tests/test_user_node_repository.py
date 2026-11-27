"""Existence checks on a user's node / node-model restrictions.

Bug: both checks ran ``select(Model).where(user_id=...)`` with no LIMIT and
called ``scalar_one_or_none()``. That call requires zero or one rows, so a
user restricted to two or more nodes (a normal, supported setup) made every
request from that user raise ``MultipleResultsFound`` and return 500.

The fake session applies a statement's LIMIT the way a database would and
reproduces the real ``scalar_one_or_none()`` contract (raise on >1 row).
"""

import pytest
from sqlalchemy.exc import MultipleResultsFound

from app.repositories.user_node_model_repository import UserNodeModelRepository
from app.repositories.user_node_repository import UserNodeRepository


class _FakeScalarResult:
    def __init__(self, rows):
        self._rows = rows

    def scalar_one_or_none(self):
        if len(self._rows) > 1:
            raise MultipleResultsFound(
                "Multiple rows were found when one or none was required"
            )
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, matching_rows):
        self._matching_rows = matching_rows

    async def execute(self, stmt):
        rows = list(self._matching_rows)
        limit = stmt._limit_clause
        if limit is not None:
            rows = rows[: limit.value]
        return _FakeScalarResult(rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, expected", [([1, 2], True), ([1], True), ([], False)])
async def test_has_any_node_restriction(rows, expected):
    repo = UserNodeRepository(_FakeSession(matching_rows=rows))

    assert await repo.has_any_node_restriction(user_id=7) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("rows, expected", [([1, 2, 3], True), ([1], True), ([], False)])
async def test_has_any_node_model_restriction(rows, expected):
    repo = UserNodeModelRepository(_FakeSession(matching_rows=rows))

    assert await repo.has_any_node_model_restriction(user_id=7) is expected
