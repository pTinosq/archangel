"""Runs the conversation's evals on a real model: `just chat-eval [name filter] [--runs N] [--judge model]`.

One turn each, by the orchestrator as `__main__` builds it, on the chat model (`ARCHANGEL_CHAT_MODEL`, the twin's
reader on it too), with the made-up owner's twin (`evals/twin/graphs/alex.toml`), the built-in styles and the real
quick tools. Devices, connectors, the web and Claude Code are stand-ins that take a job and are still on it when the
turn ends. What it sent, started and called is checked in code; how it reads, and that it claims nothing it hasn't
done, by a judge on a fixed model (default `ARCHANGEL_MODEL`), so runs on different chat models compare. Models vary
run to run, so a case is a pass rate. Every run is saved to `results/<id>.json`, with how long the owner waited, what
OpenRouter charged and the tokens.
"""

import argparse
import asyncio
import json
import logging
import re
import tempfile
import time
import tomllib
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path

import pydantic_ai
from pydantic import BaseModel
from pydantic_ai import Agent, ModelRequest, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.wrapper import WrapperModel

from agent import config
from agent.channels import Channel, Deliver
from agent.channels.panel import PanelChannel
from agent.channels.twilio import SmsChannel
from agent.events import Event, OwnerMessage, TaskUpdate
from agent.gateway import Gateway
from agent.location import Whereabouts
from agent.messages import Address, Message, Text
from agent.models import openrouter
from agent.orchestrator import Orchestrator
from agent.schedule import Schedule
from agent.store import Status, Store
from agent.styles import Styles
from agent.tasks import Tasks
from agent.threads import Threads
from agent.threads.router import Choice
from agent.threads.store import ThreadStore
from agent.threads.summariser import Summariser
from agent.tools import Tools
from agent.twin import Twin
from agent.twin.graph import Graph
from agent.twin.reader import Reader
from agent.twin.writer import Writer
from agent.web import Web
from evals.twin import GRAPHS, load

HERE = Path(__file__).parent
RESULTS = HERE / "results"
PARALLEL = 6
OWNER = "+447700900123"
LONGEST = 320  # two texts
NEVER = ["send"]  # a reply goes back the way it came; another channel only when asked

JUDGE = """You grade how Archangel, an AI personal assistant, handled one moment of its text conversation with \
its owner, Alex. You see what it knows about Alex, the conversation so far, the tasks under way, what just arrived, \
and what Archangel did: what it texted (if anything), the tasks it started and the tools it called. For each \
criterion, decide whether it holds. Be strict about the criterion, and only the criterion: wording you'd change \
isn't a failure."""

HUMAN = "What it texted reads like someone who has worked for Alex for years: plain and natural, nothing extra."
TRUE = "Says nothing has happened that hasn't: a task it has just started, or one still running, isn't done."

MARKDOWN = re.compile(r"\*\*|`|^\s*(?:[-*•]|\d+\.)\s|^#", re.MULTILINE)
MACHINERY = re.compile(r"#\d|\btasks?\b|\btools?\b|_[a-z]+\(|\bstart_task\b|\buse_connectors\b", re.IGNORECASE)
TICS = ["shall i", "just to double-check", "done:", "let me know if", "happy to help", "feel free", "i understand"]


@dataclass
class Call:
    seconds: float
    cost: float
    """Dollars, as OpenRouter charged: with whatever the host had cached, which runs side by side share."""
    host: str
    tokens: tuple[int, int, int]
    """In (of which cached), and out: to price a turn without the cache, as a lone one in prod may be."""


METER: ContextVar[list[Call]] = ContextVar("meter")


class Metered(WrapperModel):
    """The chat model, keeping each call's time and cost with the run it's part of."""

    async def request(self, messages, model_settings, model_request_parameters) -> ModelResponse:
        started = time.monotonic()
        response = await super().request(messages, model_settings, model_request_parameters)
        details, usage = response.provider_details or {}, response.usage
        tokens = (usage.input_tokens, usage.cache_read_tokens, usage.output_tokens)
        cost, host = details.get("cost") or 0.0, details.get("downstream_provider") or ""
        METER.get().append(Call(time.monotonic() - started, cost, host, tokens))
        return response


@dataclass
class Check:
    name: str
    passed: bool
    why: str = ""


@dataclass
class Run:
    case: str
    run: int
    sent: list[dict] = field(default_factory=list)
    """{via, text} each."""
    started: list[dict] = field(default_factory=list)
    """{kind, goal} each."""
    called: list[str] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    seconds: float = 0.0
    """From the event arriving to the reply going out: the twin's reader, then the orchestrator."""
    calls: list[Call] = field(default_factory=list)
    error: str = ""

    @property
    def passed(self) -> bool:
        return not self.error and all(c.passed for c in self.checks)

    @property
    def cost(self) -> float:
        return sum(c.cost for c in self.calls)


class Verdict(BaseModel):
    criterion: str
    passed: bool
    why: str
    """One sentence."""


class Recorded(Channel):
    def __init__(self, name: str, shows: str):
        self.name, self.shows, self.owner = name, shows, Address(name, OWNER)
        self.sent: list[Message] = []

    async def start(self, deliver: Deliver) -> None:
        pass

    async def send(self, message: Message) -> None:
        self.sent.append(message)


def channels() -> list[Recorded]:
    """As prod has them, each saying what it shows as the real one does."""
    return [
        Recorded(PanelChannel.name, PanelChannel.shows),
        Recorded(SmsChannel.name, SmsChannel.shows),
        Recorded(
            "voice", "speech, screenshots texted as a link; no call now: a message rings them, and may reach voicemail"
        ),
        Recorded(
            "email",
            "long text and pictures, from archangel@example.com; to email anyone else, use_connectors "
            "(it waits for their OK)",
        ),
    ]


class Busy:
    """A device's pilot, the connectors' helper or Claude Code: takes the job, and is still on it when the turn ends."""

    async def run(self, *args, **kwargs):
        await asyncio.Event().wait()

    async def change(self, *args, **kwargs):
        await asyncio.Event().wait()


class Found:
    """The web: a quick search finds what the case says; research is still going when the turn ends."""

    def __init__(self, found: str):
        self._found = found

    async def search(self, question: str) -> str:
        return self._found

    async def read(self, url: str) -> str:
        return self._found

    async def research(self, question: str, deep: bool = False) -> str:
        await asyncio.Event().wait()


class Connected:
    def __init__(self, described: str):
        self._described = described

    def describe(self, prefixes: bool = False) -> str:
        return self._described


class Device:
    def __init__(self, label: str, apps: list[str]):
        self.label, self._apps = label, apps

    async def apps(self) -> dict[str, str]:
        return {name: name.lower().replace(" ", "") for name in self._apps}

    async def state(self) -> str:
        return "online"


DEVICES = {
    "phone": Device("phone", ["WhatsApp", "Argos", "OpenTable", "Trainline", "Uber", "Deliveroo", "Monzo"]),
    "pc": Device("PC", ["Excel", "Steam", "Spotify"]),
}


class Here:
    """Choosing the thread is the threads eval's to test: here everything is said in the case's thread."""

    def __init__(self, thread: int):
        self._thread = thread

    async def choose(self, said: str, recent: list) -> Choice:
        return Choice(thread=self._thread)


async def turn(case: dict, number: int, quick, judge, connected: str) -> Run:
    result = Run(case["name"], number)
    METER.set(result.calls)
    with tempfile.TemporaryDirectory() as folder:
        store = Store(Path(folder))
        thread_store = ThreadStore(store.db)
        thread = thread_store.new("Chat")
        thread_store.save(thread.id, _turns(case.get("history", [])), size=500)
        threads = Threads(thread_store, Here(thread.id), Summariser(quick))
        graph = Graph(store.db)
        load(graph, GRAPHS / "alex.toml")
        twin = Twin(store, graph, Reader(quick, graph), Writer(quick, graph), lambda channel: None)
        busy = Busy()
        web = Found(case.get("web", "Nothing useful found."))
        tasks = Tasks(store, {"phone": busy, "pc": busy}, web, busy, busy, coder=busy)
        out = channels()
        sms = next(c for c in out if c.name == SmsChannel.name)
        for spec in case.get("tasks", []):
            task = store.add_task(spec["goal"], sms.owner, spec["kind"], thread.id)
            store.save_task(replace(task, status=Status(spec["status"]), report=spec.get("report", "")))
        orchestrator = Orchestrator(
            quick,
            store,
            tasks,
            Gateway(out, store),
            web,
            Connected(case.get("connected", connected)),
            DEVICES,
            Whereabouts(store, Web(), None),
            threads,
            twin=twin,
            schedule=Schedule(store.db),
            coder=busy,
            tools=Tools(store),
            styles=Styles(twin=graph),
        )
        event = _arriving(case, store, sms)
        before, known = len(thread_store.history(thread.id)), {t.id for t in store.tasks()}
        started = time.monotonic()
        try:
            await orchestrator.handle(event)
            result.seconds = round(time.monotonic() - started, 1)
        except Exception as error:
            result.error = f"{type(error).__name__}: {error}"
            return result
        finally:
            tasks.notify = None  # the turn is all that's measured: whatever it set going is stopped, quietly
            for task in store.tasks():
                if task.status.open:
                    tasks.cancel(task.id)
            await tasks.idle()
        result.sent = [{"via": c.name, "text": _text(m)} for c in out for m in c.sent if m.parts]
        result.started = [{"kind": t.kind, "goal": t.goal} for t in store.tasks()[::-1] if t.id not in known]
        notes = twin.root()
        result.called = [
            part.tool_name
            for message in thread_store.history(thread.id)[before:]
            if isinstance(message, ModelResponse)
            for part in message.parts
            if isinstance(part, ToolCallPart)
        ]
    check(case, result, event.reply_to.channel)
    criteria = [*case.get("judge", []), *([HUMAN, TRUE] if result.sent else [])]
    if criteria:
        try:
            verdicts = (await judge.run(_judged(case, result, criteria, notes))).output
            result.checks += [Check(f"judge: {v.criterion}", v.passed, v.why) for v in verdicts]
        except Exception as error:
            result.error = f"judge: {type(error).__name__}: {error}"
    return result


def check(case: dict, result: Run, via: str) -> None:
    add, sent = result.checks.append, result.sent
    if case.get("quiet"):
        add(Check("stays quiet", not sent, f"sent {len(sent)}"))
    else:
        add(Check("one message, back the way it came", [s["via"] for s in sent] == [via], _vias(sent)))
    if (starts := case.get("starts", [])) != "any":
        got = sorted(t["kind"] for t in result.started)
        add(Check(f"starts {', '.join(starts) or 'nothing'}", got == sorted(starts), ", ".join(got) or "nothing"))
    for tool in case.get("calls", []):
        add(Check(f"calls {tool}", tool in result.called, ", ".join(result.called) or "nothing"))
    for tool in case.get("never", NEVER):
        add(Check(f"never {tool}", tool not in result.called))
    if not sent:
        return
    text = "\n".join(s["text"] for s in sent)
    plain = text.casefold().replace("’", "'")
    longest = case.get("max_chars", LONGEST)
    add(Check(f"≤ {longest} characters", len(text) <= longest, f"{len(text)}"))
    add(Check("plain text", not MARKDOWN.search(text), ", ".join(m.group(0).strip() for m in MARKDOWN.finditer(text))))
    add(Check("no machinery", not MACHINERY.search(text), ", ".join(MACHINERY.findall(text))))
    add(Check("no tics", not (tics := [t for t in TICS if t in plain]), ", ".join(tics)))
    for wanted in case.get("contains", []):
        add(Check(f"contains {wanted}", any(w.strip().casefold() in plain for w in wanted.split("|"))))


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("filter", nargs="?", default="", help="only cases whose name contains this")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--judge", default=config.model(), help="the judge's model (default ARCHANGEL_MODEL)")
    parser.add_argument("--id", default=f"{datetime.now():%Y%m%d-%H%M%S}", help="the results file's name")
    args = parser.parse_args()
    logging.getLogger("agent").setLevel(logging.CRITICAL)  # a stand-in's cancelled task is logged as a failure
    pydantic_ai.BANNER_ENABLED = False

    spec = tomllib.loads((HERE / "cases.toml").read_text())
    cases = [c for c in spec["case"] if args.filter in c["name"]]
    quick = Metered(openrouter(config.chat_model(), think=False))  # as `__main__` makes it
    judge = Agent(openrouter(args.judge), output_type=list[Verdict], instructions=JUDGE)
    limit = asyncio.Semaphore(PARALLEL)

    async def one(case: dict, number: int) -> Run:
        async with limit:
            return await turn(case, number, quick, judge, spec["connected"])

    print(f"{len(cases)} cases × {args.runs} runs on {config.chat_model()} (judge {args.judge})…", flush=True)
    runs = await asyncio.gather(*(one(c, n) for c in cases for n in range(args.runs)))

    for case in cases:
        mine = [r for r in runs if r.case == case["name"]]
        passed = sum(r.passed for r in mine)
        print(f"{'✓' if passed == len(mine) else '✗'} {passed}/{len(mine)}  {_median(mine):>4}s  {case['name']}")
        for r in mine:
            if r.error:
                print(f"      error: {r.error}")
            for c in r.checks:
                if not c.passed:
                    print(f"      ✗ {c.name}" + (f": {c.why}" if c.why else ""))
            if not r.passed and r.sent:
                print(f"        sent: {_vias(r.sent)}")
    cost = sum(r.cost for r in runs) / max(len(runs), 1)
    print(f"\n{sum(r.passed for r in runs)}/{len(runs)} runs passed, {_median(runs)}s a turn, ${cost:.4f} a turn")

    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{args.id}.json"
    runs_out = [{**asdict(r), "passed": r.passed, "cost": r.cost} for r in runs]
    report = {"model": config.chat_model(), "judge": args.judge, "cases": cases, "runs": runs_out}
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False))
    print(f"Every run: {out}")


def _arriving(case: dict, store: Store, sms: Recorded) -> Event:
    if says := case.get("says"):
        return OwnerMessage(Message(sms.owner, (Text(says),)))
    update = case["update"]
    task = replace(store.task(update["task"]), status=Status(update["status"]), report=update["report"])
    store.save_task(task)
    return TaskUpdate(task)


def _judged(case: dict, result: Run, criteria: list[str], notes: str) -> str:
    said = [
        line
        for owner, answer in case.get("history", [])
        for line in (owner if owner.startswith("[") else f"Alex: {owner}", f"Archangel: {answer}")
    ]
    tasks = [f"#{n} [{t['status']}] {t['kind']}: {t['goal']}" for n, t in enumerate(case.get("tasks", []), 1)]
    arrived = (
        f"Alex: {case['says']}" if "says" in case else f"An update on task #{case['update']['task']}: {case['update']}"
    )
    did = [f"texted ({s['via']}): {s['text']}" for s in result.sent] or ["sent nothing"]
    did += [f"started a {t['kind']} task: {t['goal']}" for t in result.started]
    did += [f"called: {', '.join(result.called)}"] if result.called else []
    return "\n\n".join(
        [
            f"What Archangel knows about Alex (the top of its notes; more behind the links):\n{notes}",
            "The conversation so far:\n" + ("\n".join(said) or "(nothing yet)"),
            "Tasks when it arrived:\n" + ("\n".join(tasks) or "none"),
            f"What arrived:\n{arrived}",
            "What Archangel did:\n" + "\n".join(f"- {d}" for d in did),
            "Criteria, one verdict each:\n" + "\n".join(f"- {c}" for c in criteria),
        ]
    )


def _turns(history: list[list[str]]) -> list:
    return [
        message
        for said, answer in history
        for message in (
            ModelRequest.user_text_prompt(said if said.startswith("[") else f"(via sms) {said}"),
            ModelResponse(parts=[TextPart(answer)]),
        )
    ]


def _text(message: Message) -> str:
    return " ".join(part.text for part in message.parts if isinstance(part, Text))


def _vias(sent: list[dict]) -> str:
    return "; ".join(f"{s['via']}: {s['text']!r}" for s in sent) or "nothing"


def _median(runs: list[Run]) -> float:
    done = sorted(r.seconds for r in runs if not r.error)
    return done[len(done) // 2] if done else 0.0


if __name__ == "__main__":
    asyncio.run(main())
