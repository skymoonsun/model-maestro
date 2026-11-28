"""System prompts keep their history, and carry conditions.

Every change to what a prompt says or whom it targets is recorded as a new
version, and any earlier version can be restored. Switching a prompt on or
off, or reordering it, is not a change of content and leaves the history
alone.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import admin_system_prompts as api
from app.models_db import AuditLog, SystemPrompt, SystemPromptVersion
from app.repositories import system_prompt_version_repository as versioning
from app.repositories.system_prompt_version_repository import (
    SystemPromptVersionRepository,
    content_changed,
)
from tests._sqlite_session import open_sqlite_session, session_maker_for

REQUEST = SimpleNamespace(client=None)
PERSONA = {"match": "all", "groups": [{"match": "all", "conditions": [
    {"source": "header", "key": "x-persona", "op": "equals", "value": "human"},
]}]}


@pytest.fixture
def session(monkeypatch):
    adapter = open_sqlite_session(
        [SystemPrompt.__table__, SystemPromptVersion.__table__, AuditLog.__table__])
    monkeypatch.setattr(api, "async_session_maker", session_maker_for(adapter))
    monkeypatch.setattr(api.system_prompt_service, "invalidate_cache", AsyncMock())
    return adapter


async def _create(**overrides):
    fields = dict(scope_type="model", scope_value="qwen3", prompt="Be brief.")
    fields.update(overrides)
    return await api.create_system_prompt(api.SystemPromptCreate(**fields), REQUEST, admin="root")


async def _update(prompt_id, **fields):
    return await api.update_system_prompt(prompt_id, api.SystemPromptUpdate(**fields), REQUEST, admin="root")


async def _history(prompt_id):
    return await api.list_system_prompt_versions(prompt_id, admin="root")


# --- what counts as a change of content ---------------------------------------

def test_content_fields_decide_whether_a_version_is_due():
    row = SimpleNamespace(prompt="a", scope_type="model", scope_value="m", description=None, conditions=None)

    assert content_changed(row, {"prompt": "b"}) is True
    assert content_changed(row, {"conditions": PERSONA}) is True
    assert content_changed(row, {"prompt": "a", "scope_value": "m"}) is False
    assert content_changed(row, {"is_active": False, "priority": 9}) is False
    assert content_changed(row, {}) is False


# --- create -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_new_prompt_starts_at_version_one_with_its_first_snapshot(session):
    created = await _create(conditions=PERSONA)

    assert created.version == 1
    assert created.conditions == PERSONA
    assert created.conditions_summary == "header x-persona = human"
    history = await _history(created.id)
    assert [(v.version, v.change_note, v.created_by, v.prompt) for v in history] == [
        (1, "created", "root", "Be brief."),
    ]


@pytest.mark.asyncio
async def test_conditions_are_stored_in_their_normal_form(session):
    messy = {"match": "ALL", "groups": [
        {"conditions": [{"source": "user", "op": "exists", "value": "ignored", "junk": 1}]},
        {"match": "any", "conditions": []},
    ]}

    created = await _create(conditions=messy)

    assert created.conditions == {"match": "all", "groups": [
        {"match": "all", "conditions": [{"source": "user", "op": "exists"}]},
    ]}


@pytest.mark.asyncio
async def test_invalid_conditions_are_rejected_with_the_reasons(session):
    bad = {"groups": [{"conditions": [{"source": "planet", "op": "equals", "value": "x"}]}]}

    with pytest.raises(HTTPException) as exc:
        await _create(conditions=bad)

    assert exc.value.status_code == 400
    assert "source" in str(exc.value.detail)
    assert (await session.execute(select(SystemPrompt))).scalars().all() == []


# --- update -------------------------------------------------------------------

@pytest.mark.asyncio
async def test_changing_the_text_records_a_new_version(session):
    created = await _create()

    updated = await _update(created.id, prompt="Be thorough.")

    assert (updated.version, updated.prompt) == (2, "Be thorough.")
    assert [(v.version, v.prompt) for v in await _history(created.id)] == [
        (2, "Be thorough."), (1, "Be brief."),
    ]


@pytest.mark.asyncio
async def test_switching_off_or_reordering_records_no_version(session):
    created = await _create()

    updated = await _update(created.id, is_active=False, priority=7)

    assert (updated.version, updated.is_active, updated.priority) == (1, False, 7)
    assert len(await _history(created.id)) == 1


@pytest.mark.asyncio
async def test_resending_the_same_content_records_no_version(session):
    created = await _create(description="note")

    updated = await _update(created.id, prompt="Be brief.", scope_value="qwen3", description="note")

    assert updated.version == 1


@pytest.mark.asyncio
async def test_conditions_are_changed_cleared_or_left_alone(session):
    created = await _create(conditions=PERSONA)

    untouched = await _update(created.id, priority=3)
    cleared = await _update(created.id, conditions=None)

    assert (untouched.version, untouched.conditions) == (1, PERSONA)
    assert (cleared.version, cleared.conditions, cleared.conditions_summary) == (2, None, "")
    history = await _history(created.id)
    assert [v.conditions for v in history] == [None, PERSONA]


@pytest.mark.asyncio
async def test_update_with_invalid_conditions_changes_nothing(session):
    created = await _create()

    with pytest.raises(HTTPException) as exc:
        await _update(created.id, prompt="changed", conditions={"groups": "x"})

    assert exc.value.status_code == 400
    assert (await api.list_system_prompts(admin="root"))[0].prompt == "Be brief."


@pytest.mark.asyncio
async def test_only_the_newest_versions_are_kept(session, monkeypatch):
    monkeypatch.setattr(versioning, "VERSION_RETENTION", 3)
    created = await _create()

    for number in range(5):
        await _update(created.id, prompt=f"text {number}")

    assert [v.version for v in await _history(created.id)] == [6, 5, 4]


@pytest.mark.asyncio
async def test_a_version_number_taken_by_a_concurrent_edit_is_a_conflict(session, monkeypatch):
    created = await _create()

    async def collide(self, *args, **kwargs):
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(SystemPromptVersionRepository, "snapshot", collide)

    with pytest.raises(HTTPException) as exc:
        await _update(created.id, prompt="changed")

    assert exc.value.status_code == 409


# --- reading the history ------------------------------------------------------

@pytest.mark.asyncio
async def test_a_single_version_can_be_read(session):
    created = await _create(description="first")
    await _update(created.id, prompt="Be thorough.", description="second")

    first = await api.get_system_prompt_version(created.id, 1, admin="root")

    assert (first.version, first.prompt, first.description, first.scope_value) == (
        1, "Be brief.", "first", "qwen3",
    )


@pytest.mark.asyncio
async def test_history_of_a_missing_prompt_or_version_is_404(session):
    created = await _create()

    for call in (
        api.list_system_prompt_versions(999, admin="root"),
        api.get_system_prompt_version(created.id, 42, admin="root"),
        api.restore_system_prompt_version(created.id, 42, REQUEST, admin="root"),
    ):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 404


# --- restore ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_restoring_brings_the_content_back_as_a_new_version(session):
    created = await _create(conditions=PERSONA, description="first")
    await _update(created.id, prompt="Be thorough.", scope_type="group", scope_value="fast",
                  conditions=None, description="second")
    await _update(created.id, is_active=False, priority=9)

    restored = await api.restore_system_prompt_version(created.id, 1, REQUEST, admin="root")

    assert (restored.version, restored.prompt, restored.scope_type, restored.scope_value) == (
        3, "Be brief.", "model", "qwen3",
    )
    assert (restored.conditions, restored.description) == (PERSONA, "first")
    # Whether the prompt is on, and where it sits, is not content: it stays as it is now.
    assert (restored.is_active, restored.priority) == (False, 9)
    newest = (await _history(created.id))[0]
    assert (newest.version, newest.change_note, newest.created_by) == (3, "restored from v1", "root")


@pytest.mark.asyncio
async def test_changes_are_audited(session):
    created = await _create()
    await _update(created.id, prompt="Be thorough.")
    await api.restore_system_prompt_version(created.id, 1, REQUEST, admin="root")

    logs = (await session.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()

    assert [log.action for log in logs] == [
        "create_system_prompt", "update_system_prompt", "restore_system_prompt_version",
    ]
    assert logs[1].details["version"] == 2
    assert logs[2].details == {"scope_type": "model", "scope_value": "qwen3",
                               "restored_from": 1, "version": 3}
