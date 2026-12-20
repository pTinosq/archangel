import asyncio
import json

import httpx
import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import FunctionModel

from agent import activity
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


def _refused(status: int, body: object, name: str = "m") -> FunctionModel:
    def fail(messages, info):
        raise ModelHTTPError(status, name, body)

    return FunctionModel(fail)


KEY = "sk-or-v1-0123456789abcdefWXYZ"
LIMIT = {
    "error": {
        "message": "This API key's spend limit does not cover another paid tool call in this request.",
        "code": 400,
        "metadata": {"provider_name": "perplexity", "raw": f"rejected {KEY}"},
    }
}


@pytest.mark.parametrize("deep", [False, True])
def test_a_refused_model_falls_back_to_the_next_in_order(deep):
    refused = _refused(400, LIMIT)
    researcher = Researcher(refused, refused, None, fallbacks=[_refused(402, LIMIT), ESSAY], deep_fallbacks=[ESSAY])
    assert asyncio.run(researcher.research("q", deep=deep)) == RESEARCH


def test_every_refusal_is_quoted_with_keys_removed_when_all_models_refuse():
    credit = {"message": "Insufficient credits"}
    researcher = Researcher(_refused(400, LIMIT, "a/one"), ESSAY, None, fallbacks=[_refused(402, credit, "b/two")])
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(researcher.research("q"))
    text = str(raised.value)
    assert "a/one: HTTP 400" in text and "spend limit does not cover another paid tool call" in text
    assert '"provider_name": "perplexity"' in text  # everything else in the body stays
    assert "b/two: HTTP 402" in text and "Insufficient credits" in text
    assert KEY not in text and "[key]" in text and "openrouter.ai/settings/keys" in text


@pytest.mark.parametrize("status, body", [(500, "boom"), (400, {"error": {"message": "invalid schema"}})])
def test_other_errors_do_not_fall_back(status, body):
    researcher = Researcher(_refused(status, body), ESSAY, None, fallbacks=[ESSAY])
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
