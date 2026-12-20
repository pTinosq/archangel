import asyncio
import json

import httpx2
from pydantic_ai import Agent
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider

from agent.models import Unthinking, short_name

MANDATORY = {"error": {"message": "Reasoning is mandatory for this endpoint and cannot be disabled.", "code": 400}}


def unthinking(must_reason: bool) -> tuple[Unthinking, list[dict]]:
    """A model through a fake OpenRouter that, if `must_reason`, refuses any call with reasoning off. Returns the
    reasoning each call asked for."""
    asked: list[dict] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        reasoning = json.loads(request.content).get("reasoning", {})
        asked.append(reasoning)
        if must_reason and reasoning.get("effort") == "none":
            return httpx2.Response(400, json=MANDATORY)
        message = {"role": "assistant", "content": "Hi."}
        completion = {"id": "1", "object": "chat.completion", "created": 0, "model": "x/y", "provider": "Host"}
        return httpx2.Response(
            200, json=completion | {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    return Unthinking(OpenRouterModel("x/y", provider=OpenRouterProvider(api_key="k", http_client=client))), asked


def test_reasoning_is_off_where_the_model_allows():
    model, asked = unthinking(must_reason=False)
    assert asyncio.run(Agent(model).run("hi")).output == "Hi."
    assert asked == [{"effort": "none"}]


def test_a_model_that_must_reason_gets_the_least_it_takes_from_then_on():
    model, asked = unthinking(must_reason=True)
    agent = Agent(model)
    assert asyncio.run(agent.run("hi")).output == "Hi."
    assert asyncio.run(agent.run("hi again")).output == "Hi."
    least = {"effort": "low", "enabled": True}
    assert asked == [{"effort": "none"}, least, least]  # refused once, not on every message


def test_a_fallback_chain_is_shown_by_its_first_model():
    chain = FallbackModel(FunctionModel(lambda *_: None, model_name="perplexity/sonar"), FunctionModel(lambda *_: None))
    assert short_name(chain) == "sonar"
