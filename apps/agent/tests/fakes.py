"""Stand-ins shared by the tests: channels and pilots that record what happens to them, a scripted model, and the
in-process web."""

import asyncio
import tempfile
from pathlib import Path

import httpx
import pydantic_ai
from fastapi import FastAPI
from pydantic_ai import ModelMessage, ModelRequest, ModelResponse, RequestUsage, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from agent import background
from agent.channels import Channel, Deliver
from agent.channels.login import GitHub
from agent.channels.panel import PanelChannel
from agent.connectors import Connectors
from agent.gateway import Gateway
from agent.location import Whereabouts
from agent.messages import Address, Image, Message, Text
from agent.orchestrator import Orchestrator
from agent.prompts import Prompts
from agent.reports import Report
from agent.runs import Outcome
from agent.schedule import Schedule
from agent.store import Status, Store
from agent.styles import Styles
from agent.tasks import Tasks
from agent.threads import Threads
from agent.threads.router import Choice
from agent.threads.store import Thread, ThreadStore
from agent.threads.summariser import Summary
from agent.tools import Tools
from agent.twin.graph import ROOT, Graph
from agent.twin.writer import Episode
from agent.web import Web

SCREEN = Image(b"jpg", "image/jpeg")


def scripted(*calls: tuple[str, dict], note: str | None = None) -> FunctionModel:
    """A model that makes each call in turn, then ends with `note`, or else every result it saw joined by " | ": in text,
    or through `done` where the agent takes none (the pilot)."""

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        made = sum(isinstance(m, ModelResponse) for m in messages)
        if made < len(calls):
            return ModelResponse(parts=[ToolCallPart(*calls[made])])
        seen = [str(p.content) for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        text = note if note is not None else " | ".join(seen) or "Done."  # empty text isn't an answer
        end = TextPart(text) if info.allow_text_output else ToolCallPart("done", {"report": text})
        return ModelResponse(parts=[end])

    return FunctionModel(model)


def say(text: str) -> ModelResponse:
    return ModelResponse(parts=[TextPart(text)])


def call(tool: str, **args) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool, args)])


async def request(app: FastAPI, method: str, url: str, cookies: dict | None = None, **kwargs) -> httpx.Response:
    """`app` called in-process, as a browser or a webhook would; returns once what the call set going is done."""
    transport = httpx.ASGITransport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost", cookies=cookies) as client:
        response = await client.request(method, url, **kwargs)
    await background.idle()
    return response


class FakeChannel(Channel):
    def __init__(self, name: str, inbound: list[str] = ()):
        self.name = name
        self.owner = Address(name, "owner")
        self.inbound = inbound
        self.sent: list[Message] = []

    async def start(self, deliver: Deliver) -> None:
        for text in self.inbound:
            await deliver(Message(self.owner, (Text(text),)))

    async def send(self, message: Message) -> None:
        self.sent.append(message)


class FakePilot:
    """Records a step, then returns `outcome`; by default asks for approval first and does what the owner said."""

    def __init__(self, outcome: Outcome | None = None, hold: asyncio.Event | None = None):
        self.outcome = outcome
        self.hold = hold
        self.calls: list[tuple[str, object]] = []

    async def run(self, goal, record, paused=None, answer=None, inbox=None, said=None) -> Outcome:
        self.calls.append((goal, answer))
        self.inbox = inbox
        self.said = said
        record("Tapped the Post button.", SCREEN)
        if self.hold:
            await self.hold.wait()
        if self.outcome:
            return self.outcome
        if not paused:
            return Outcome(Status.NEEDS_APPROVAL, "Approve: post it?", run=pydantic_ai.Conversation(), screen=SCREEN)
        return Outcome(Status.DONE if answer.approved else Status.FAILED, f"Owner said {answer.text}.", screen=SCREEN)


class FakeResearcher:
    """Answers at once; `hold` keeps deep research going until set."""

    def __init__(self, hold: asyncio.Event | None = None):
        self.hold = hold

    async def search(self, question: str) -> str:
        return f"Quick answer to {question}."

    async def read(self, url: str) -> str:
        return f"The page at {url}."

    async def research(self, question: str, deep: bool = False) -> str:
        if self.hold:
            await self.hold.wait()
        return f"{'Everything' if deep else 'All'} about {question}."


class FakeReporter:
    def __init__(self):
        self.supplied: list = []

    async def write(self, topic: str, material: str, supplied=()) -> Report:
        self.supplied = list(supplied)
        return Report(tldr=f"{topic}: the gist.", title=topic, pages=[f"<p>{material}</p>"])


class FakeDevice:
    """A device as the orchestrator sees it: its apps, and whether it's there."""

    def __init__(self, label: str, apps: dict[str, str], state: str | None = "online"):
        self.label = label
        self._apps = apps
        self._state = state

    async def apps(self) -> dict[str, str]:
        return self._apps

    async def state(self) -> str | None:
        return self._state


def devices(pc: str | None = None) -> dict[str, FakeDevice]:
    """The phone, online, and a PC in state `pc` (None: there's never been one)."""
    return {
        "phone": FakeDevice("phone", {"WhatsApp": "com.whatsapp", "Michelin Guide": "com.michelin"}),
        "pc": FakeDevice("PC", {"Excel": "Microsoft.Office.EXCEL.EXE.15"}, pc),
    }


class FakeHelper(FakePilot):
    """To tasks, the helper is a pilot without the phone."""


class FakeConnectors:
    def __init__(self, described: str = ""):
        self.described = described

    def describe(self) -> str:
        return self.described


class FakeRouter:
    """Carries on the latest thread, as there was one conversation before threads; `choices`, in turn, if given."""

    def __init__(self, *choices: Choice):
        self.choices = list(choices)
        self.heard: list[tuple[str, list[int]]] = []

    async def choose(self, said: str, recent: list[Thread]) -> Choice:
        self.heard.append((said, [thread.id for thread in recent]))
        if self.choices:
            return self.choices.pop(0)
        return Choice(thread=recent[0].id) if recent else Choice(thread=None, title="Chat")


class FakeSummariser:
    def __init__(self):
        self.read: list[list[str]] = []

    async def summarise(self, thread: Thread, said: list[str], before: str = "") -> Summary:
        self.read.append([f"(before: {before})", *said] if before else said)
        return Summary(title=f"{thread.title} (summed up)", summary=f"{len(said)} lines about {thread.title}.")


def threads(store: Store, router: FakeRouter | None = None, summariser: FakeSummariser | None = None) -> Threads:
    """Real threads, in the store's file, with a router and summariser that need no model."""
    return Threads(ThreadStore(store.db), router or FakeRouter(), summariser or FakeSummariser())


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def turn(said: str, answer: str, tokens: int = 100) -> list[ModelMessage]:
    """One exchange by sms, as a thread keeps it; `tokens`: how much the call that answered read."""
    return [
        ModelRequest.user_text_prompt(f"(via sms) {said}"),
        ModelResponse(parts=[TextPart(answer)], usage=RequestUsage(input_tokens=tokens)),
    ]


def tasks(store: Store, pilot: FakePilot | None = None, **parts) -> Tasks:
    """Real tasks on stand-ins: `pilot` (by default a FakePilot) on the phone, fake research, reports and helper;
    `parts`, by Tasks' own names, replace or add to them."""
    stand_ins = {"researcher": FakeResearcher(), "reporter": FakeReporter(), "helper": FakeHelper()}
    return Tasks(store, **{"pilots": {"phone": pilot or FakePilot()}, **stand_ins, **parts})


def panel(
    store: Store,
    github: GitHub | None = None,
    address: str | None = None,
    prompts: Prompts | None = None,
    delivered: list[Message] | None = None,
) -> FastAPI:
    """The panel's web app on `store`, behind sign-in with `github` at `address`, editing `prompts`; what the owner sends
    from it goes in `delivered`."""
    web = Web(github, address=address)
    connectors = Connectors(store, "http://localhost", Path(tempfile.mkdtemp()))
    tools = Tools(store, httpx.AsyncClient())
    graph, schedule = Graph(store.db), Schedule(store.db)
    channel = PanelChannel(store, prompts or Prompts(store), connectors, tools, graph, threads(store), schedule, web)
    if delivered is not None:

        async def deliver(message: Message) -> None:
            delivered.append(message)

        channel._deliver = deliver  # as start() would, without waiting for the server to close
    return web.finish()


class FakeCoder:
    """Claude Code on GitHub: every request comes back as PR #12."""

    def __init__(self):
        self.changes: list[tuple[str, str, int | None]] = []
        self.merged: list[int] = []

    async def change(self, request, branch, record, found=lambda run: None, run=None) -> tuple[bool, str]:
        """`run`: picked up after a restart, so nothing new starts."""
        self.changes.append((request, branch, run))
        if run is None:
            found(7)
            record("Claude Code is on it: https://github.com/runs/7")
        return True, f"https://github.com/pull/12 (tests pass)\n{request}"

    async def branch(self, pr: int) -> str:
        return f"archangel/pr-{pr}"

    async def merge(self, pr: int) -> str:
        self.merged.append(pr)
        return f"Merged PR #{pr}."


class FakeWriter:
    """The twin's writer: keeps each episode it's given and says it noted `note`."""

    def __init__(self, note: str = "Noted."):
        self.read: list[Episode] = []
        self.note = note

    async def notice(self, episode: Episode) -> str:
        self.read.append(episode)
        return self.note


def uber_graph(store: Store) -> Graph:
    """A made-up owner's twin: what to call him, and how he takes an Uber."""
    graph = Graph(store.db)
    graph.write(ROOT, "- Call him Alex.")
    graph.add("Uber", "- **Personal:** the cheapest ride.\n- Always 5 stars, never tip.")
    graph.link(ROOT, "Uber", "rides", "cheapest, 5 stars, no tip")
    return graph


class FakeTwin:
    """A context twin that knows nothing, and finds nothing in what's said."""

    @property
    def tools(self) -> pydantic_ai.FunctionToolset:
        return pydantic_ai.FunctionToolset()

    def root(self) -> str:
        return ""

    async def hear(self, said: str) -> str:
        return ""

    def remember(self, what: str) -> None:
        pass


def an_orchestrator(store: Store, respond, *channels: Channel, **given):
    """An orchestrator on `FunctionModel(respond)`, talking over `channels`; fakes for every part not `given` (by the
    parameter's name)."""
    fakes = {
        "tasks": lambda: tasks(store),
        "gateway": lambda: Gateway(list(channels), store),
        "researcher": FakeResearcher,
        "connectors": FakeConnectors,
        "devices": devices,
        "whereabouts": lambda: Whereabouts(store, Web(), None),
        "threads": lambda: threads(store),
        "twin": FakeTwin,
        "schedule": lambda: Schedule(store.db),
        "tools": lambda: Tools(store, kinds=[]),
        "styles": Styles,
    }
    made = {name: make() for name, make in fakes.items() if name not in given}
    return Orchestrator(FunctionModel(respond), store, **made, **given)
