import asyncio
import json

import httpx
import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.function import FunctionModel

from agent import activity, config
from agent.models import TRUSTED, openrouter
from agent.research import TAVILY, Researcher, key_status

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
        with pytest.raises(RuntimeError, match="spend limit does not cover"):
            asyncio.run(researcher.research("q", deep=deep))


KEY = "sk-or-v1-0123456789abcdefWXYZ"
BODY = {
    "error": {
        "message": "This API key's spend limit does not cover another paid tool call in this request.",
        "code": 400,
        "metadata": {"provider_name": "perplexity", "raw": f"rejected {KEY}"},
    }
}


def _openrouter(key_data: dict | None = None, status: int = 200) -> httpx.AsyncClient:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path.endswith("/key") and request.headers["Authorization"] == f"Bearer {KEY}"
        return httpx.Response(status, json={"data": key_data} if key_data is not None else {"error": "no"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.seen = seen  # type: ignore[attr-defined]
    return client


def test_the_refusal_shows_the_raw_body_status_the_key_state_and_hides_only_keys():
    via = "ARCHANGEL_RESEARCH_API_KEY (…WXYZ) at https://openrouter.ai/api/v1"
    key_data = {
        "label": "sk-or-v1-012...WXYZ", "limit": 500, "limit_remaining": 480.5, "limit_reset": "monthly",
        "usage": 19.5, "usage_daily": 1.5, "effective_budget": 480.5,
    }  # fmt: skip
    http = _openrouter(key_data)
    researcher = Researcher(_refused(400, BODY), ESSAY, None, via=via, key=KEY, http=http)
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(researcher.research("q"))
    text = str(raised.value)
    assert "HTTP 400" in text and "spend limit does not cover another paid tool call" in text
    assert '"provider_name": "perplexity"' in text  # everything else in the body stays
    assert KEY not in text and "[key]" in text
    assert "limit_remaining: 480.5" in text and "limit_reset: monthly" in text and "effective_budget: 480.5" in text
    assert "usage_daily vs limit: 1.5 of 500" in text and "key: …WXYZ" in text
    assert via in text and "ARCHANGEL_RESEARCH_FALLBACKS" in text and "openrouter.ai/settings/keys" in text
    assert len(http.seen) == 1


def test_a_failing_key_lookup_is_reported_not_raised():
    assert "HTTP 401" in asyncio.run(key_status(_openrouter(None, 401), KEY))
    assert KEY not in asyncio.run(key_status(_openrouter(None, 401), KEY))


def test_a_refused_model_falls_back_to_the_next_in_order():
    for deep in (False, True):
        researcher = Researcher(
            _refused(400, BODY), _refused(402, BODY), None,
            fallbacks=[_refused(400, BODY), ESSAY], deep_fallbacks=[ESSAY], key=KEY, http=_openrouter({}),
        )  # fmt: skip
        assert asyncio.run(researcher.research("q", deep=deep)) == RESEARCH


def test_every_refusal_is_reported_when_all_models_refuse():
    other = {"message": "Insufficient credits"}
    researcher = Researcher(
        _refused(400, BODY), ESSAY, None, fallbacks=[_refused(402, other)], key=KEY, http=_openrouter({})
    )
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(researcher.research("q"))
    text = str(raised.value)
    assert "HTTP 400" in text and "HTTP 402" in text and "Insufficient credits" in text


def test_other_errors_do_not_fall_back():
    researcher = Researcher(_refused(500, "boom"), ESSAY, None, fallbacks=[ESSAY])
    with pytest.raises(ModelHTTPError):
        asyncio.run(researcher.research("q"))


def test_a_genuine_bad_request_does_not_fall_back():
    researcher = Researcher(_refused(400, {"error": {"message": "invalid schema"}}), ESSAY, None, fallbacks=[ESSAY])
    with pytest.raises(ModelHTTPError):
        asyncio.run(researcher.research("q"))


def test_fallbacks_and_providers_come_from_the_environment(monkeypatch):
    assert config.research_fallbacks(False) == config.RESEARCH_FALLBACKS and config.research_providers() == []
    assert config.research_fallbacks(True) == config.DEEP_RESEARCH_FALLBACKS
    monkeypatch.setenv("ARCHANGEL_RESEARCH_FALLBACKS", "")
    assert config.research_fallbacks(False) == []  # set but empty: none
    monkeypatch.setenv("ARCHANGEL_RESEARCH_FALLBACKS", " a/one, b/two ,")
    monkeypatch.setenv("ARCHANGEL_DEEP_RESEARCH_FALLBACKS", "c/three")
    monkeypatch.setenv("ARCHANGEL_RESEARCH_PROVIDERS", "perplexity,openai")
    assert config.research_fallbacks(False) == ["a/one", "b/two"]
    assert config.research_fallbacks(True) == ["c/three"]
    assert config.research_providers() == ["perplexity", "openai"]
    assert config.research_providers(deep=True) == ["perplexity", "openai"]
    monkeypatch.setenv("ARCHANGEL_DEEP_RESEARCH_PROVIDERS", "openai")
    assert config.research_providers(deep=True) == ["openai"] and config.research_providers() == ["perplexity", "openai"]


def test_a_provider_order_replaces_the_trusted_order(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k" * 20)
    routing = openrouter("x/y", providers=["perplexity"]).settings["openrouter_provider"]
    assert routing["order"] == ["perplexity"] and set(routing["only"]) >= {"perplexity", *TRUSTED}
    assert openrouter("x/y").settings["openrouter_provider"]["order"] == TRUSTED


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
