"""A group member is routed to the nodes that serve IT.

For a group request the node lookup also gets the names of the other group
members (``routing_catalog_names``), so a member that is listed on a node
under another spelling is still found.

Bug: those names were merged unconditionally. A member that had its own nodes
also inherited the nodes of every other member, so a node retry went to a
node that does not serve the model at all — the retries came back 404 and
buried the real error (say, a 400 from the member's own node).
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.proxy import OllamaProxy

CATALOG = {
    "kimi-k25": [{"node_id": 4, "base_url": "https://llm/kimi/v1"}],
    "openai-gpt-oss-120b": [{"node_id": 3, "base_url": "https://llm/gpt-oss/v1"}],
    "deepseek-v4-pro:cloud": [{"node_id": 9, "base_url": "https://cloud/v1"}],
    "glm-5:cloud": [{"node_id": 7, "base_url": "https://cloud-b/v1"}],
}


async def _nodes_for(name, include_unavailable=False):
    return list(CATALOG.get(name, []))


async def _pool(model_name, routing_catalog_names, real_names=None):
    real_names = real_names or {}
    proxy = OllamaProxy()
    with patch("app.node_manager.node_manager.get_nodes_for_model", AsyncMock(side_effect=_nodes_for)), \
            patch("app.proxy.model_mapper") as mapper:
        mapper.get_real_model_name.side_effect = lambda n: real_names.get(n, n)
        mapper.get_all_real_names.side_effect = lambda n: [real_names.get(n, n)]
        nodes, _ = await proxy._gather_nodes_for_model_candidates(
            model_name, routing_catalog_names=routing_catalog_names,
        )
    return [n["node_id"] for n in nodes]


@pytest.mark.asyncio
async def test_member_with_own_nodes_never_borrows_other_members_nodes():
    assert await _pool("kimi-k25", ["kimi-k25", "openai-gpt-oss-120b"]) == [4]


@pytest.mark.asyncio
async def test_member_found_under_its_mapped_real_name_counts_as_its_own_node():
    pool = await _pool("glm-5", ["glm-5", "openai-gpt-oss-120b"], real_names={"glm-5": "glm-5:cloud"})

    assert pool == [7]


@pytest.mark.asyncio
async def test_member_without_own_nodes_still_uses_the_group_alias_pool():
    assert await _pool("deepseek-v4-pro", ["deepseek-v4-pro", "deepseek-v4-pro:cloud"]) == [9]


@pytest.mark.asyncio
async def test_a_plain_model_request_is_unaffected():
    assert await _pool("kimi-k25", None) == [4]


# --- a display name with several mappings -------------------------------------

def _mapper(*rows):
    from app.config import ModelMappingManager

    mapper = ModelMappingManager()
    mapper._index_rows([
        {"display_name": d, "real_name": r, "node_ids": list(n), "context_length": None, "capabilities": None}
        for d, r, n in rows
    ])
    return mapper


@pytest.mark.asyncio
async def test_nodes_are_found_under_every_real_name_of_a_display_name():
    mapper = _mapper(("glm-5", "glm-5:cloud", [7]), ("glm-5", "kimi-k25", [4]))
    proxy = OllamaProxy()

    with patch("app.node_manager.node_manager.get_nodes_for_model", AsyncMock(side_effect=_nodes_for)), \
            patch("app.proxy.model_mapper", mapper):
        nodes, primary_real = await proxy._gather_nodes_for_model_candidates("glm-5")

    assert sorted(n["node_id"] for n in nodes) == [4, 7]
    assert primary_real == "glm-5:cloud"


@pytest.mark.asyncio
async def test_request_body_names_the_model_as_the_chosen_node_knows_it():
    mapper = _mapper(("glm-5", "glm-5:cloud", [7]), ("glm-5", "kimi-k25", [4]))
    proxy = OllamaProxy()
    body = {"model": "glm-5:cloud", "messages": []}

    with patch("app.proxy.model_mapper", mapper), \
            patch.object(proxy, "_resolve_selected_node_id", AsyncMock(return_value=4)):
        rebound = await proxy._rebind_body_to_node(body, {"model": "glm-5"}, "https://llm/kimi/v1")

    assert rebound["model"] == "kimi-k25"


def test_routing_of_a_multi_mapped_name_is_limited_to_its_pinned_nodes():
    mapper = _mapper(("glm-5", "glm-5:cloud", [7]), ("glm-5", "kimi-k25", [4]))
    proxy = OllamaProxy()

    with patch("app.proxy.model_mapper", mapper):
        allowed, _ = proxy._prepare_routing_allowed({"model": "glm-5"}, "glm-5")

    assert sorted(allowed) == [4, 7]

