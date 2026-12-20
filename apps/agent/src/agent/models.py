"""Where Archangel meets the model library: building models, and turning our types into model input."""

import logging
from collections.abc import Callable, Sequence

from pydantic_ai import BinaryContent, ModelHTTPError, ModelResponse, UserContent
from pydantic_ai.models import Model
from pydantic_ai.models.openrouter import OpenRouterModel, OpenRouterModelSettings, OpenRouterReasoning
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.providers.openrouter import OpenRouterProvider

from agent import config
from agent.messages import Image, Part, Text

log = logging.getLogger(__name__)

Instructions = str | Callable[[], str]
"""A fixed prompt, or one read at the start of each run so edits apply without a restart."""


TIMEOUT = 120
"""Seconds for one model call. A stalled one otherwise waits the client's 10 minutes (then is retried twice), and
the orchestrator answers one message at a time: everything the owner says waits behind it."""


TRUSTED = [
    *("digitalocean", "deepinfra", "wafer", "parasail", "fireworks", "together", "baseten", "novita"),  # open models
    *("anthropic", "openai", "perplexity", "typesafe"),  # makers
    *("amazon-bedrock", "google-vertex", "azure", "claude-on-aws"),  # clouds serving makers' models
]
"""The only hosts OpenRouter may send a call to: the first that serves the model, then, if it fails, the next (the
owner's order). An open model like DeepSeek has dozens, some running cut-down copies that answer gibberish (Morph's
did, for minutes). A new model may need its host added here."""


def openrouter(
    name: str,
    timeout: float = TIMEOUT,
    think: bool = True,
    api_key: str | None = None,
    providers: list[str] | None = None,
) -> Model:
    """Every model goes through OpenRouter, so any of its models works by name, on a `TRUSTED` host. A call taking
    over `timeout` seconds is abandoned and retried. `think=False` turns reasoning off where the model allows it
    (`Unthinking`): DeepSeek's can run to a minute on one step, and neither its effort levels nor a token cap reliably
    bound it. `api_key`: a key of its own (its own spend limit on OpenRouter); default the shared one. `providers`:
    hosts to try, in this order, instead of `TRUSTED`'s (the operator names them, so they are trusted too)."""
    provider = OpenRouterProvider(api_key=api_key or config.openrouter_api_key())
    routing = {"order": providers, "only": [*providers, *TRUSTED]} if providers else {"order": TRUSTED, "only": TRUSTED}
    model = OpenRouterModel(
        name, provider=provider, settings=OpenRouterModelSettings(timeout=timeout, openrouter_provider=routing)
    )
    return model if think else Unthinking(model)


_OFF: OpenRouterReasoning = {"effort": "none"}
_LEAST: OpenRouterReasoning = {"effort": "low", "enabled": True}


class Unthinking(WrapperModel):
    """Reasoning off. Some models refuse a call without it ("Reasoning is mandatory"): those get the least they take,
    from the first refusal on, rather than an apology for every message the owner sends."""

    def __init__(self, wrapped: OpenRouterModel):
        super().__init__(wrapped)
        self.reasoning = _OFF

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        settings = {**(model_settings or {}), "openrouter_reasoning": self.reasoning}
        try:
            return await super().request(messages, settings, model_request_parameters)
        except ModelHTTPError as error:
            if self.reasoning is _LEAST or error.status_code != 400 or "mandatory" not in str(error.body).lower():
                raise
            log.info("%s won't answer without reasoning: from now on, as little as it takes", self.model_name)
            self.reasoning = _LEAST
            return await super().request(
                messages, {**settings, "openrouter_reasoning": _LEAST}, model_request_parameters
            )


def content(image: Image) -> BinaryContent:
    return BinaryContent(data=image.data, media_type=image.media_type)


def prompt(parts: Sequence[Part | str]) -> list[UserContent]:
    return [part if isinstance(part, str) else part.text if isinstance(part, Text) else content(part) for part in parts]


def describe(parts: Sequence[Part | str]) -> str:
    """For logs: the text, with images as placeholders rather than bytes."""
    return " ".join(
        part if isinstance(part, str) else part.text if isinstance(part, Text) else "[image]" for part in parts
    )


def short_name(model: Model | str) -> str:
    """openai/gpt-6-luna → gpt-6-luna: how a model is named where it's shown, e.g. the cockpit."""
    return str(getattr(model, "model_name", model)).split("/")[-1]
