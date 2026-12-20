from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from agent.events import Event
from agent.messages import Address, Message

if TYPE_CHECKING:  # agent.web imports this package's login
    from agent.web import Web

Deliver = Callable[[Message | Event], Awaitable[None]]
"""The owner's messages, and anything else a channel sees that the orchestrator should hear about."""


class Channel(ABC):
    """A medium the owner talks to Archangel through: a terminal, a chat app, email, a phone line.

    All channels feed one conversation. A channel only moves messages; what to say, and where, is decided upstream.
    """

    name: str
    shows = "text"
    """What the owner sees through it, so the orchestrator knows, e.g. that a call can't show a picture."""
    owner: Address
    """Where the owner is reached on this channel, for messages Archangel starts rather than answers."""

    @abstractmethod
    async def start(self, deliver: Deliver) -> None:
        """Receive the owner's messages (and any notices), passing each to `deliver`, until the medium closes."""

    @abstractmethod
    async def send(self, message: Message) -> None:
        """Deliver a message from Archangel to `message.address`."""


class WebChannel(Channel):
    """A channel the owner reaches through Archangel's web server (a webhook, the panel's API): open while it serves."""

    def __init__(self, web: "Web"):
        self._web = web
        self._deliver: Deliver | None = None

    async def start(self, deliver: Deliver) -> None:
        self._deliver = deliver
        await self._web.closed()
