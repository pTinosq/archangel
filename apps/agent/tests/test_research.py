import asyncio
import json

import httpx
import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import FunctionModel

from agent import activity, config
from agent.research import TAVILY, Researcher

ESSAY = FunctionModel(
    lambda messages, info: ModelResponse(
        parts=[TextPart("Tesco closes at 5pm.[1]")],
        provider_details={
            "annotations": [
                {"type": "url_citation", "url_citation": {"url": url, "title": ""}}
                for url in ("https://tesco.com/a", "https://b.uk")
            ]
        },
    )
)
RESEARCH = "Tesco closes at 5pm.[1]\n\nSources:\n[1] https://tesco.com/a\n[2] https://b.uk"


def test_research_cites_its_sources():
    assert asyncio.run(Researcher(ESSAY, ESSAY, None).research("When does Tesco close?")) == RESEARCH


def _refused(status: int, body: object) -> FunctionModel:
    def fail(messages, info):
        raise ModelHTTPError(status, "m", body)

    return FunctionModel(fail)


@pytest.mark.parametrize("status", [400, 402])
def test_a_spent_limit_is_explained_to_the_operator(status):
    body = {"message": "This API key's spend limit does not cover another paid tool call in this request."}
    researcher = Researcher(_refused(status, body), _refused(status, body), None)
    for deep in (False, True):
        with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY"):
            asyncio.run(researcher.research("q", deep=deep))


def test_the_spend_limit_error_quotes_the_provider_and_names_the_key():
    body = {"message": "This API key's spend limit does not cover another paid tool call in this request."}
    via = "ARCHANGEL_RESEARCH_API_KEY (…wxyz) at https://openrouter.ai/api/v1"
    researcher = Researcher(_refused(400, body), ESSAY, None, via=via)
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(researcher.research("q"))
    text = str(raised.value)
    assert body["message"] in text
    assert via in text
    assert "openrouter.ai/settings/keys" in text and "separate from account credit" in text


def test_research_uses_its_own_key_when_set(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "shared-key-0000000000")
    assert config.research_api_key() == ("shared-key-0000000000", "OPENROUTER_API_KEY")
    monkeypatch.setenv("ARCHANGEL_RESEARCH_API_KEY", "research-key-1111111111")
    assert config.research_api_key() == ("research-key-1111111111", "ARCHANGEL_RESEARCH_API_KEY")
    via = config.research_via()
    assert "…1111" in via and "research-key" not in via and "openrouter.ai" in via


def test_a_short_key_is_not_fingerprinted():
    assert "abcd" not in config.key_fingerprint("abcd")


def test_other_model_errors_pass_through():
    researcher = Researcher(_refused(500, "boom"), ESSAY, None)
    with pytest.raises(ModelHTTPError):
        asyncio.run(researcher.research("q"))


def test_quick_searches_return_web_results():
    def tavily(request: httpx.Request) -> httpx.Response:
        assert (str(request.url), json.loads(request.content)) == (f"{TAVILY}/search", {"query": "Tesco hours"})
        return httpx.Response(200, json={"results": [{"title": "Tesco", "url": "https://tesco.com", "content": "8–5"}]})

    researcher = Researcher(ESSAY, ESSAY, httpx.AsyncClient(transport=httpx.MockTransport(tavily)))
    assert asyncio.run(researcher.search("Tesco hours")) == "Tesco (https://tesco.com)\n8–5"


def test_no_quick_search_without_a_key():
    assert asyncio.run(Researcher(ESSAY, ESSAY, None).search("Tesco hours")).startswith("Web search isn't set up")


def test_pages_a_search_points_to_are_read_in_full():
    page = "Letterboxd's Top 500 Films: 1. Harakiri"

    def tavily(request: httpx.Request) -> httpx.Response:
        assert (str(request.url), json.loads(request.content)) == (f"{TAVILY}/extract", {"urls": ["https://boxd.it/x"]})
        return httpx.Response(200, json={"results": [{"url": "https://boxd.it/x", "raw_content": page}]})

    researcher = Researcher(ESSAY, ESSAY, httpx.AsyncClient(transport=httpx.MockTransport(tavily)))
    assert asyncio.run(researcher.read("https://boxd.it/x")) == page
    calls = [(n.source, n.target, n.target_role) for n in activity._recent if n.kind == "service"]
    assert calls == [("archangel", "tavily", "service"), ("tavily", "archangel", "part")]  # in the cockpit
