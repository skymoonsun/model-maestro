"""Data access for the credential vault, against real SQL."""

import pytest
from sqlalchemy import text

from app.models_db import Credential, OllamaNode
from app.repositories.credential_repository import CredentialRepository
from tests._sqlite_session import open_sqlite_session


@pytest.fixture
def session():
    return open_sqlite_session([Credential.__table__, OllamaNode.__table__])


async def _add_node(session, name, credential_id, is_active=True):
    await session.execute(
        text(
            "INSERT INTO nodes (name, base_url, node_type, is_active, warmup_enabled, "
            "auto_sync_enabled, auto_cookie_refresh, credential_id) "
            "VALUES (:name, :url, 'openai', :active, 1, 1, 0, :cred)"
        ),
        {"name": name, "url": f"https://{name}.example/v1", "active": is_active, "cred": credential_id},
    )
    await session.commit()


@pytest.mark.asyncio
async def test_created_credential_is_found_by_id_and_slug(session):
    repo = CredentialRepository(session)

    row = await repo.create(
        name="Team OpenAI", slug="team-openai", service_key="openai", secret_encrypted="cipher",
    )

    assert row.id is not None
    assert row.is_active is True
    assert (await repo.get_by_id(row.id)).slug == "team-openai"
    assert (await repo.get_by_slug("team-openai")).id == row.id
    assert await repo.get_by_slug("missing") is None


@pytest.mark.asyncio
async def test_list_by_service_returns_only_that_service(session):
    repo = CredentialRepository(session)
    await repo.create(name="A", slug="a", service_key="openai", secret_encrypted="x")
    await repo.create(name="B", slug="b", service_key="anthropic", secret_encrypted="x")

    assert [c.slug for c in await repo.list_by_service("anthropic")] == ["b"]
    assert sorted(c.slug for c in await repo.list_all()) == ["a", "b"]


@pytest.mark.asyncio
async def test_update_leaves_fields_that_were_not_given(session):
    repo = CredentialRepository(session)
    row = await repo.create(
        name="A", slug="a", description="first", service_key="openai", secret_encrypted="old",
    )

    updated = await repo.update(row, secret_encrypted="new", description=None)

    assert updated.secret_encrypted == "new"
    assert updated.description == "first"
    assert updated.name == "A"


@pytest.mark.asyncio
async def test_node_usage_counts_every_node_and_lists_only_active_ones(session):
    repo = CredentialRepository(session)
    used = await repo.create(name="A", slug="a", service_key="openai", secret_encrypted="x")
    unused = await repo.create(name="B", slug="b", service_key="openai", secret_encrypted="x")
    await _add_node(session, "n1", used.id)
    await _add_node(session, "n2", used.id, is_active=False)

    assert await repo.count_nodes(used.id) == 2
    assert await repo.count_nodes(unused.id) == 0
    assert len(await repo.list_active_node_ids(used.id)) == 1


@pytest.mark.asyncio
async def test_deleted_credential_is_gone(session):
    repo = CredentialRepository(session)
    row = await repo.create(name="A", slug="a", service_key="openai", secret_encrypted="x")

    await repo.delete(row)

    assert await repo.get_by_slug("a") is None
