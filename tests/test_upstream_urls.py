"""How a request URL is built for a node, and how a node is recognised from one.

Node types and what their ``base_url`` means:

- ``openai``: the provider's API ROOT, version segment included when the
  provider has one (``https://api.openai.com/v1``,
  ``https://api.deepinfra.com/v1/openai``, the bare ``https://api.perplexity.ai``).
  Only the path AFTER the gateway's own ``/v1`` is appended.
- ``vllm``: vLLM always serves the OpenAI API under ``/v1``. A bare base
  (``http://vllm:8000``) gets the full ``/v1/...`` path — unchanged from
  before; a base that already ends in ``/v1`` gets only the sub-path.
- everything else: ``base_url`` + endpoint, unchanged.
"""

import pytest

from app.proxy import OllamaProxy
from app.upstream_urls import compose_upstream_url, norm_base_for_match, same_base

CASES = [
    # node_type, base_url, endpoint, expected
    ("openai", "https://api.openai.com/v1", "/v1/chat/completions", "https://api.openai.com/v1/chat/completions"),
    ("openai", "https://api.openai.com/v1/", "/v1/chat/completions", "https://api.openai.com/v1/chat/completions"),
    ("openai", "https://open.bigmodel.cn/api/paas/v4", "/v1/chat/completions",
     "https://open.bigmodel.cn/api/paas/v4/chat/completions"),
    ("openai", "https://api.deepinfra.com/v1/openai", "/v1/embeddings", "https://api.deepinfra.com/v1/openai/embeddings"),
    ("openai", "https://generativelanguage.googleapis.com/v1beta/openai", "/v1/models",
     "https://generativelanguage.googleapis.com/v1beta/openai/models"),
    ("openai", "https://api.perplexity.ai", "/v1/chat/completions", "https://api.perplexity.ai/chat/completions"),
    ("openai", "https://openrouter.ai/api/v1", "/v1/completions", "https://openrouter.ai/api/v1/completions"),
    ("vllm", "http://vllm:8000", "/v1/chat/completions", "http://vllm:8000/v1/chat/completions"),
    ("vllm", "http://vllm:8000/", "/v1/models", "http://vllm:8000/v1/models"),
    ("vllm", "http://vllm:8000/v1", "/v1/chat/completions", "http://vllm:8000/v1/chat/completions"),
    ("vllm", "https://llm.example/llm/kimi", "/v1/chat/completions", "https://llm.example/llm/kimi/v1/chat/completions"),
    ("vllm", "https://integrate.api.nvidia.com", "/v1/chat/completions",
     "https://integrate.api.nvidia.com/v1/chat/completions"),
    ("ollama", "http://ollama:11434", "/api/chat", "http://ollama:11434/api/chat"),
    ("ollama", "http://ollama:11434", "/v1/chat/completions", "http://ollama:11434/v1/chat/completions"),
    ("bedrock", "https://bedrock-runtime.us-east-1.amazonaws.com", "/v1/chat/completions",
     "https://bedrock-runtime.us-east-1.amazonaws.com/v1/chat/completions"),
]


@pytest.mark.parametrize("node_type, base_url, endpoint, expected", CASES)
def test_compose_upstream_url(node_type, base_url, endpoint, expected):
    assert compose_upstream_url(base_url, endpoint, node_type) == expected


@pytest.mark.parametrize("node_type, base_url, endpoint, _expected", CASES)
def test_the_node_is_recognised_from_the_url_it_was_sent_to(node_type, base_url, endpoint, _expected):
    url = compose_upstream_url(base_url, endpoint, node_type)

    derived = OllamaProxy._base_url_from_request_url(url, endpoint, "")

    # The derived base may lack a trailing version segment; it must still
    # identify the same node.
    assert same_base(derived, base_url), (derived, base_url)


def test_norm_strips_a_trailing_version_segment():
    assert norm_base_for_match("https://llm.example/llm/bgem3/v1") == "https://llm.example/llm/bgem3"
    assert norm_base_for_match("https://llm.example/llm/bgem3") == "https://llm.example/llm/bgem3"
    assert norm_base_for_match("https://api.openai.com/v1") == "https://api.openai.com"
    assert norm_base_for_match("https://openrouter.ai/api/v1") == "https://openrouter.ai/api"
    assert norm_base_for_match("https://api.openai.com/v1/") == "https://api.openai.com"
    assert norm_base_for_match("https://host/v1beta") == "https://host"
    assert norm_base_for_match("https://open.bigmodel.cn/api/paas/v4") == "https://open.bigmodel.cn/api/paas"


def test_norm_leaves_other_paths_alone():
    assert norm_base_for_match("http://194.87.188.8:11434") == "http://194.87.188.8:11434"
    assert norm_base_for_match("https://bedrock-runtime.us-east-1.amazonaws.com") == \
        "https://bedrock-runtime.us-east-1.amazonaws.com"
    # a version that is not the LAST segment is part of the address
    assert norm_base_for_match("https://api.deepinfra.com/v1/openai") == "https://api.deepinfra.com/v1/openai"
    assert norm_base_for_match("https://host.com/v1/models/x") == "https://host.com/v1/models/x"
    assert norm_base_for_match("") == ""
    assert norm_base_for_match(None) == ""


def test_same_base():
    assert same_base("https://api.openai.com", "https://api.openai.com/v1")
    assert same_base("http://vllm:8000/", "http://vllm:8000")
    assert not same_base("https://api.openai.com/v1", "https://api.other.com/v1")
    assert not same_base("", "https://api.openai.com/v1")
    assert not same_base(None, None)
