"""Routing by what a request is about: a classifier model names the category, or embeddings find the nearest."""

import asyncio

import pytest
from fastapi import HTTPException

from app import content_routing, internal_calls
from app.content_routing import (
    best_category,
    classifier_messages,
    classify_by_content,
    classify_by_meaning,
    cosine,
    last_user_text,
    match_category,
    validate_categories,
)

CATEGORIES = [
    {"name": "code", "description": "Programming questions"},
    {"name": "legal", "description": "Contracts and law"},
    {"name": "code review", "description": "Reviewing a diff"},
]


def _chat(*texts):
    return {"messages": [{"role": "user", "content": text} for text in texts]}


# --- what is classified -------------------------------------------------------

def test_only_the_last_user_message_is_classified():
    request = {"messages": [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": [{"type": "text", "text": "fix this "}, {"type": "text", "text": "bug"},
                                     {"type": "image_url", "image_url": {"url": "x"}}]},
    ]}

    assert last_user_text(request) == "fix this bug"
    assert last_user_text({"messages": [{"role": "assistant", "content": "x"}]}) == ""
    assert last_user_text(None) == ""


def test_classifier_is_told_the_categories_and_to_answer_with_one_name():
    system, user = classifier_messages(CATEGORIES, "fix this bug")

    assert system["role"] == "system" and user == {"role": "user", "content": "fix this bug"}
    assert "- code: Programming questions" in system["content"]
    assert "code, legal, code review" in system["content"]


# --- reading the classifier's answer ------------------------------------------

@pytest.mark.parametrize("answer, expected", [
    ("code", "code"),
    ("  Legal\n", "legal"),
    ("The category is: legal.", "legal"),
    ("code review", "code review"),
    ("This looks like a code review request", "code review"),
    ("<think>could be legal or code</think>code", "code"),
    ("decode this", None),
    ("something else entirely", None),
    ("", None),
    (None, None),
])
def test_answer_is_matched_to_a_category(answer, expected):
    assert match_category(answer, [c["name"] for c in CATEGORIES]) == expected


# --- classifying with a model -------------------------------------------------

@pytest.mark.asyncio
async def test_content_classification_asks_the_model_and_returns_the_category():
    asked = {}

    async def ask(model, messages, timeout):
        asked.update(model=model, messages=messages, timeout=timeout)
        return "legal"

    label = await classify_by_content("router-model", CATEGORIES, _chat("review my contract"), 8.0, ask=ask)

    assert label == "legal"
    assert (asked["model"], asked["timeout"]) == ("router-model", 8.0)
    assert asked["messages"][-1]["content"] == "review my contract"


@pytest.mark.asyncio
@pytest.mark.parametrize("request_data, answer", [
    (_chat("hello"), None),
    (_chat("hello"), "no idea"),
    ({"messages": []}, "code"),
], ids=["no-answer", "unknown-label", "nothing-to-classify"])
async def test_content_classification_that_fails_gives_no_category(request_data, answer):
    async def ask(model, messages, timeout):
        return answer

    assert await classify_by_content("m", CATEGORIES, request_data, 8.0, ask=ask) is None


@pytest.mark.asyncio
async def test_content_classification_needs_a_model_and_categories():
    async def ask(model, messages, timeout):
        raise AssertionError("must not be asked")

    assert await classify_by_content(None, CATEGORIES, _chat("x"), 8.0, ask=ask) is None
    assert await classify_by_content("m", [], _chat("x"), 8.0, ask=ask) is None


# --- classifying by meaning ---------------------------------------------------

def test_cosine_similarity():
    assert cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(-1.0)
    assert cosine([], [1.0]) == -1.0
    assert cosine([1.0], [1.0, 2.0]) == -1.0
    assert cosine([0.0, 0.0], [1.0, 0.0]) == -1.0


def test_nearest_category_wins_unless_it_is_below_the_threshold():
    vectors = {"code": [1.0, 0.0], "legal": [0.0, 1.0]}

    assert best_category([0.9, 0.1], vectors) == ("code", pytest.approx(0.9939, abs=1e-3))
    assert best_category([0.6, 0.5], vectors, threshold=0.9) is None
    assert best_category([0.6, 0.5], vectors, threshold=0.5)[0] == "code"
    assert best_category(None, vectors) is None
    assert best_category([1.0, 0.0], {}) is None


def _embedder(table):
    calls = []

    async def embed(model, text, timeout):
        calls.append((model, text))
        return table.get(text)

    return embed, calls


@pytest.mark.asyncio
async def test_meaning_classification_embeds_the_message_and_each_category():
    content_routing._category_vectors.clear()
    embed, calls = _embedder({
        "is this clause enforceable": [0.1, 0.9],
        "code: Programming questions": [1.0, 0.0],
        "legal: Contracts and law": [0.0, 1.0],
        "code review: Reviewing a diff": [0.9, 0.1],
    })

    found = await classify_by_meaning("embed-model", CATEGORIES, _chat("is this clause enforceable"), 8.0, embed=embed)

    assert found[0] == "legal" and found[1] > 0.9
    assert ("embed-model", "is this clause enforceable") in calls


@pytest.mark.asyncio
async def test_category_vectors_are_embedded_once_per_model():
    content_routing._category_vectors.clear()
    table = {"q": [1.0, 0.0], "code: Programming questions": [1.0, 0.0],
             "legal: Contracts and law": [0.0, 1.0], "code review: Reviewing a diff": [0.5, 0.5]}
    embed, calls = _embedder(table)

    await classify_by_meaning("m1", CATEGORIES, _chat("q"), 8.0, embed=embed)
    await classify_by_meaning("m1", CATEGORIES, _chat("q"), 8.0, embed=embed)
    await classify_by_meaning("m2", CATEGORIES, _chat("q"), 8.0, embed=embed)

    category_calls = [c for c in calls if c[1] != "q"]
    assert len(category_calls) == 6  # three for m1 (once), three for m2
    assert len([c for c in calls if c[1] == "q"]) == 3  # the message is embedded every time


@pytest.mark.asyncio
async def test_meaning_classification_degrades_when_embeddings_are_missing():
    content_routing._category_vectors.clear()
    nothing, _ = _embedder({})
    only_message, _ = _embedder({"q": [1.0, 0.0]})

    assert await classify_by_meaning("m", CATEGORIES, _chat("q"), 8.0, embed=nothing) is None
    assert await classify_by_meaning("m", CATEGORIES, _chat("q"), 8.0, embed=only_message) is None
    assert await classify_by_meaning("m", CATEGORIES, {"messages": []}, 8.0, embed=only_message) is None


@pytest.mark.asyncio
async def test_the_category_vector_cache_is_bounded(monkeypatch):
    content_routing._category_vectors.clear()
    monkeypatch.setattr(content_routing, "_MAX_CACHED_VECTORS", 4)

    async def embed(model, text, timeout):
        return [1.0, 0.0]

    for number in range(10):
        await classify_by_meaning("m", [{"name": f"c{number}"}], _chat("q"), 8.0, embed=embed)

    assert len(content_routing._category_vectors) <= 4


# --- categories as an admin enters them ---------------------------------------

def test_categories_are_cleaned_and_checked():
    cleaned, errors = validate_categories([
        {"name": " code ", "description": " Programming ", "junk": 1},
        {"name": "legal"},
    ])

    assert errors == []
    assert cleaned == [{"name": "code", "description": "Programming"}, {"name": "legal", "description": ""}]


@pytest.mark.parametrize("raw, fragment", [
    ("x", "list"),
    ([{"description": "no name"}], "name"),
    ([{"name": "a"}, {"name": "A"}], "duplicate"),
    (["x"], "object"),
], ids=["not-a-list", "no-name", "duplicate", "not-an-object"])
def test_malformed_categories_are_reported(raw, fragment):
    cleaned, errors = validate_categories(raw)

    assert cleaned == [] and fragment in " ".join(errors)


def test_no_categories_is_fine():
    assert validate_categories(None) == ([], [])


# --- the gateway calling a model on its own behalf ----------------------------

class _FakeProxy:
    def __init__(self, result=None, error=None, delay=0.0, nested=None):
        self.result, self.error, self.delay, self.nested = result, error, delay, nested
        self.calls = []

    async def proxy_request(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.nested:
            return {"nested": await self.nested()}
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def proxy(monkeypatch):
    def install(**kwargs):
        import app.proxy as proxy_module

        fake = _FakeProxy(**kwargs)
        monkeypatch.setattr(proxy_module, "ollama_proxy", fake)
        return fake

    return install


@pytest.mark.asyncio
async def test_chat_call_goes_through_the_gateway_and_returns_the_text(proxy):
    fake = proxy(result={"choices": [{"message": {"role": "assistant", "content": "legal"}}]})

    text = await internal_calls.chat_text("router-model", [{"role": "user", "content": "x"}], 8.0)

    assert text == "legal"
    (call,) = fake.calls
    assert (call["method"], call["endpoint"], call["stream"], call["username"]) == (
        "POST", "/v1/chat/completions", False, None)
    assert call["data"]["model"] == "router-model" and call["data"]["temperature"] == 0


@pytest.mark.asyncio
async def test_embed_call_returns_the_vector(proxy):
    fake = proxy(result={"model": "e", "embeddings": [[0.1, 0.2, 0.3]]})

    assert await internal_calls.embed("embed-model", "some text", 8.0) == [0.1, 0.2, 0.3]
    assert fake.calls[0]["endpoint"] == "/api/embed"
    assert fake.calls[0]["data"] == {"model": "embed-model", "input": "some text"}


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"error": HTTPException(status_code=503, detail="down")},
    {"error": RuntimeError("boom")},
    {"result": {"unexpected": "shape"}},
    {"result": "not a dict"},
    {"result": {"choices": []}},
], ids=["http-error", "exception", "odd-shape", "not-a-dict", "no-choices"])
async def test_a_failed_call_gives_nothing_instead_of_raising(proxy, kwargs):
    proxy(**kwargs)

    assert await internal_calls.chat_text("m", [], 8.0) is None
    assert await internal_calls.embed("m", "x", 8.0) is None


@pytest.mark.asyncio
async def test_a_slow_call_is_given_up_on(proxy):
    proxy(result={"choices": [{"message": {"content": "late"}}]}, delay=0.5)

    assert await internal_calls.chat_text("m", [], 0.05) is None


@pytest.mark.asyncio
async def test_a_call_made_from_inside_such_a_call_is_refused(proxy):
    async def nested():
        return await internal_calls.chat_text("another-model", [], 8.0)

    fake = proxy(nested=nested)

    assert await internal_calls.chat_text("m", [], 8.0) is None
    assert len(fake.calls) == 1  # the nested call never reached the proxy


@pytest.mark.asyncio
async def test_the_callers_request_state_is_left_alone(proxy):
    from app import routing_trace
    from app.services import attempt_trail

    class _Resetting(_FakeProxy):
        async def proxy_request(self, **kwargs):
            attempt_trail.start()
            routing_trace.start()
            return {"choices": [{"message": {"content": "code"}}]}

    import app.proxy as proxy_module

    proxy()
    proxy_module.ollama_proxy = _Resetting()
    attempt_trail.start()
    attempt_trail.record_upstream("m", "http://node", 503, "outer failure")
    routing_trace.start()
    routing_trace.begin("outer", "flow", "alice", {})

    assert await internal_calls.chat_text("m", [], 8.0) == "code"

    assert len(attempt_trail.entries()) == 1
    assert routing_trace.context() == {}
    assert internal_calls.inside_internal_call() is False
