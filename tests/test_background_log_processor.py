"""The activity-log queue survives a corrupt record.

Bug: ``background_tasks`` referenced ``json.JSONDecodeError`` in its except
clauses without importing ``json``. A record that failed to decode raised
NameError instead of being skipped; the outer handler swallowed it, and every
record already popped from Redis in that pass was dropped without being
written.
"""

import pytest

from app import background_tasks as bt


class _FakeRedisClient:
    def __init__(self, records):
        self._records = list(records)
        self._llen_calls = 0

    async def llen(self, key):
        self._llen_calls += 1
        if self._llen_calls > 1:
            bt.SHUTDOWN_EVENT.set()  # end the loop after the first pass
            return 0
        return len(self._records)

    async def lpop(self, key):
        return self._records.pop(0) if self._records else None


class _FakeRedisManager:
    _connected = True

    def __init__(self, client):
        self.redis_client = client


@pytest.fixture
def processed(monkeypatch):
    batches = []

    async def fake_process_batch(batch):
        batches.append(batch)

    monkeypatch.setattr(bt, "process_batch", fake_process_batch)
    monkeypatch.setattr(bt, "POLL_INTERVAL", 0)
    bt.SHUTDOWN_EVENT.clear()
    yield batches
    bt.SHUTDOWN_EVENT.clear()


@pytest.mark.asyncio
async def test_corrupt_record_is_skipped_and_the_rest_of_the_batch_is_written(processed, monkeypatch):
    client = _FakeRedisClient([
        '{"username": "ayse", "model_name": "a"}',
        "{not json",
        '{"username": "mehmet", "model_name": "b"}',
    ])
    monkeypatch.setattr(bt, "redis_manager", _FakeRedisManager(client))

    await bt.background_processor()

    assert processed == [[
        {"username": "ayse", "model_name": "a"},
        {"username": "mehmet", "model_name": "b"},
    ]]
