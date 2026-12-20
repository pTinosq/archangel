"""The agent the owner talks to. It manages work rather than doing it: starts tasks on the phone or PC, research and
tasks in the owner's connected services, answers quick questions from live data (`agent.tools`) or the web, relays
tasks' questions, decides what to
do when they fail, and keeps the owner informed on whichever channel suits.

One conversation whatever the channel, kept as threads, one per topic: each event is answered in its thread, seeing
that thread's history rather than the last of everything (`agent.threads`). Events (owner messages, task updates,
notices) are handled one at a time, in order.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.models import Model

from agent import activity, history, logs
from agent.coder import Coder
from agent.connectors import Connectors
from agent.devices.relay import Device, DeviceError
from agent.events import Event, OwnerMessage, Scheduled
from agent.gateway import Gateway
from agent.location import Whereabouts
from agent.messages import Message, Text, text_of
from agent.models import Instructions, describe, prompt
from agent.research import Researcher
from agent.runs import Answer
from agent.schedule import DEFAULT_RUNS, TIMEZONE, Job, Schedule, parse, when
from agent.store import Kind, Status, Store
from agent.styles import Audience, Styles
from agent.tasks import Tasks
from agent.threads import Threads
from agent.threads.store import Thread
from agent.threads.text import ago
from agent.tools import Tools
from agent.twin import Twin

log = logging.getLogger(__name__)

TOOL_RETRIES = 3
FINISHED_TASKS_SHOWN = 5
INSTRUCTIONS = (Path(__file__).parent / "instructions.md").read_text()


def _same(a: str, b: str) -> bool:
    """The same thing to do, said the same way but for case and spacing."""
    return " ".join(a.lower().split()) == " ".join(b.lower().split())


@dataclass
class Turn:
    """One event being answered: the tools' deps, so nothing of it is left on the orchestrator for the next."""

    event: Event
    thread: Thread
    arrived_to: str  # the situation as the event arrived
    ends: bool = False  # the reply is the last word on a call
    stopped: bool = False  # a scheduled repeat has ended itself in this run


def stay_quiet(ctx: RunContext[Turn]) -> str:
    """Tell the owner nothing this time, instead of replying: nothing they'd want to hear yet, like a repeat's check
    that found no change, or a step on the way to what they asked for."""
    if ctx.deps.event.from_owner:
        raise ModelRetry("The owner spoke to you: answer them.")
    return ""  # the gateway sends nothing for nothing


class Orchestrator:
    def __init__(
        self,
        model: Model,
        store: Store,
        tasks: Tasks,
        gateway: Gateway,
        researcher: Researcher,
        connectors: Connectors,
        devices: Mapping[str, Device],
        whereabouts: Whereabouts,
        threads: Threads,
        twin: Twin,
        schedule: Schedule,
        tools: Tools,
        styles: Styles,
        instructions: Instructions = INSTRUCTIONS,
        coder: Coder | None = None,  # None without a GitHub token: no improve or merge
    ):
        self._store = store
        self._tasks = tasks
        self._threads = threads
        self._gateway = gateway
        self._connectors = connectors
        self._devices = devices  # by the kind of task done on each: "phone", "pc"
        self._twin = twin
        self._schedule = schedule
        self._quick = tools
        self._styles = styles
        # One event at a time, in order: a turn saves its thread's history back whole, so two at once in a thread
        # would lose one's words.
        self._lock = asyncio.Lock()
        tasks.notify = whereabouts.notify = self.handle
        self._agent = Agent(
            model,
            name="orchestrator",
            deps_type=Turn,
            instructions=[instructions, lambda ctx: ctx.deps.arrived_to],
            retries=TOOL_RETRIES,
            output_type=[str, ToolOutput(stay_quiet, name="stay_quiet", max_retries=TOOL_RETRIES)],
            capabilities=[ProcessHistory(history.recent), ProcessHistory(history.forget_old_screenshots)],
            toolsets=[threads.tools, twin.tools, tools.toolset, styles.tools],
        )

        @self._agent.tool
        async def start_task(
            ctx: RunContext[Turn], goal: str, report_via: str | None = None, on: Literal["phone", "pc"] = "phone"
        ) -> str:
            """Start a task on a device in the background, `on` the phone or the PC; you'll get an update when it
            finishes or needs the owner.

            Describe the whole goal and what to find out, e.g. "Open WhatsApp and read the latest message from Alex".
            Never for Archangel's own code (its GitHub repo, README, panel, abilities): that's improve.
            Updates come back where you're talking now. Set `report_via` only if the owner asked for the results
            elsewhere: "voice" rings them, even if they're on a call now.
            """
            if await devices[on].state() is None:
                return f"There's no {devices[on].label}: none has ever connected."
            return start(ctx, goal, report_via, on)

        @self._agent.tool
        async def research(
            ctx: RunContext[Turn], question: str, deep: bool = False, report_via: str | None = None
        ) -> str:
            """Start research on the web in the background; a report (a link and a tldr) comes back. Not on a device,
            so it runs beside device tasks. `report_via` as for start_task.

            Normally a minute or two and a few pence: many sources, good rather than exhaustive. `deep`: exhaustive,
            ~5 minutes and ~70p. Offer it with its cost when they want it thorough; set it only once they've agreed.
            """
            if deep and not ctx.deps.event.owner_asked:
                return "Only the owner can agree to deep research's cost. Ask them."
            return start(ctx, question, report_via, "deep research" if deep else "research")

        @self._agent.tool
        async def use_connectors(ctx: RunContext[Turn], goal: str, report_via: str | None = None) -> str:
            """Start a task in the owner's connected services (listed above) in the background, e.g. "Summarise
            today's unread emails". Quicker and surer than a device, and runs beside them; it can't touch the phone
            or PC. `report_via` as for start_task."""
            return start(ctx, goal, report_via, "connectors")

        def start(ctx: RunContext[Turn], goal: str, report_via: str | None, kind: Kind, pr: int | None = None) -> str:
            event = ctx.deps.event
            report_to = event.reply_to
            if report_via and not (report_to := gateway.owner(report_via)):
                return no_channel(report_via)
            task = tasks.start(goal, report_to, kind, ctx.deps.thread.id, pr)
            if isinstance(event, Scheduled):
                schedule.started(event.job.id, task.id)
            return f"Started task #{task.id}."

        def no_channel(name: str) -> str:
            return f"No channel {name!r}. Channels: {', '.join(gateway.channels)}."

        @self._agent.tool_plain
        async def search_web(question: str) -> str:
            """Search the web, in seconds: results with their sources, to answer from. Opening times, facts, news."""
            try:
                return await researcher.search(question)
            except Exception as error:  # the model or OpenRouter; the conversation goes on
                log.exception("Search failed")
                return f"Search failed: {error}"

        @self._agent.tool_plain
        async def read_page(url: str) -> str:
            """Read a web page in full, in seconds: e.g. the list or page a search result only points to."""
            try:
                return await researcher.read(url)
            except Exception as error:  # Tavily; the conversation goes on
                log.exception("Reading a page failed")
                return f"Couldn't read it: {error}"

        @self._agent.tool_plain
        async def installed_apps(on: Literal["phone", "pc"] = "phone") -> str:
            """The apps installed on the phone, or the PC."""
            try:
                return ", ".join(await devices[on].apps())
            except DeviceError as error:
                return f"Couldn't ask the {devices[on].label}: {error}"

        @self._agent.tool
        async def owner_location(ctx: RunContext[Turn]) -> str:
            """Where the owner is, for "near me" or a pickup (the phone is at home): where they last shared, how long
            ago, and a link that shares it now in one tap. Text them the link when you need it fresh; it comes back
            as a notice."""
            last = whereabouts.latest()
            known = f"Last shared {ago(last.time, time.time())}: {last}." if last else "Never shared."
            link = whereabouts.link(ctx.deps.event.reply_to)
            return f"{known} Link: {link}" if link else f"{known} No link here (no public address): ask them."

        @self._agent.tool
        async def answer_task(ctx: RunContext[Turn], id: int, answer: str, approve: bool = False) -> str:
            """Pass the owner's reply to a task waiting on them, or their new word to one running.

            Set `approve` only if the owner said yes to the action.
            """
            from_owner = ctx.deps.event.from_owner
            if (task := store.task(id)) and task.status == Status.NEEDS_APPROVAL and not from_owner:
                return "Only the owner can say yes or no to this. Ask them."
            return tasks.answer(id, Answer(answer, approve), from_owner)

        @self._agent.tool
        async def report_visibility(ctx: RunContext[Turn], id: int, public: bool | None = None) -> str:
            """Whether a report's link opens for anyone (public), or only for the owner, signed in (private, the
            default). Set `public` to change it: public to share it with someone."""
            if not store.has_page(id):
                return f"Task #{id} has no report."
            if public and not ctx.deps.event.owner_asked:
                return "Only the owner can make a report public. Ask them."
            if public is not None:
                store.make_public(id, public)
            if store.task(id).public:
                return f"Report #{id} is public: anyone with its link can read it."
            return f"Report #{id} is private: only the owner can open it, signed in."

        @self._agent.tool
        async def read_report(ctx: RunContext[Turn], report: str) -> str:
            """The full text of a finished research report, to summarise, quote or act on. `report` is its id (the
            task's) or its link: research's answer carries only the link and a tldr. A private report opens only
            for the owner's own request."""
            digits = report.strip().rstrip("/").rpartition("/")[2].removeprefix("#")
            if not digits.isdigit() or not (html := store.page(int(digits))):
                return f"No report {report}."
            if not store.task(int(digits)).public and not ctx.deps.event.owner_asked:
                return "That report is private: only the owner can have it read. Ask them."
            return text_of(html)

        @self._agent.tool_plain
        async def redirect_task(id: int, channel: str) -> str:
            """Send a started task's updates to another channel, e.g. "text me when it's done" (sms)."""
            if not (to := gateway.owner(channel)):
                return no_channel(channel)
            return tasks.redirect(id, to)

        @self._agent.tool_plain
        async def cancel_task(id: int) -> str:
            """Stop a task."""
            return tasks.cancel(id)

        @self._agent.tool
        async def do_later(
            ctx: RunContext[Turn],
            what: str,
            at: str | None = None,
            in_minutes: float | None = None,
            every: str | None = None,
            report_via: str | None = None,
            max_runs: int = DEFAULT_RUNS,
        ) -> str:
            """Do something later, when the owner asks: "in 15 minutes get me an Uber home", "at 20:30 text me to
            call Sam", "tomorrow morning ring me with the weather". When: `at`, their local time ("2026-11-18
            08:00"), or `in_minutes`. Repeating ("every weekday at 7"): `every`, cron in their time ("0 7 * * 1-5"),
            with `at` only if it starts later. `what`: all you'll need then, as it'll read then ("today's weather",
            not "tomorrow's"), e.g. "Start a phone task: book an Uber home"; you're woken with it, in this thread.
            Replies go where you're talking now; `report_via` as for start_task ("voice" rings them).
            A repeat stops after `max_runs` (default 50, at most 200: each run costs a model call); size it to
            the need. "Check every 30 minutes until it changes": repeat, and cancel_later it yourself when it has."""
            event, thread = ctx.deps.event, ctx.deps.thread.id
            report_to = event.reply_to
            if report_via and not (report_to := gateway.owner(report_via)):
                return no_channel(report_via)
            now = time.time()
            try:
                due = parse(at, in_minutes, every, now)
            except ValueError as error:
                return str(error)
            said = event.message.text if isinstance(event, OwnerMessage) else ""
            # Said, not refused: the same thing set up twice fired twice in the same minute.
            twins = [j.id for j in schedule.upcoming() if j.thread == thread and _same(j.what, what)]
            job = schedule.add(due, what, said, report_to, thread, every or "", max_runs)
            repeats = f", then {every} (cron), at most {job.max_runs} runs" if every else ""
            done = f"Scheduled #{job.id} for {when(due, now)}{repeats}, via {report_to.channel}."
            if twins:
                done += f" {', '.join(f'#{id}' for id in twins)} here already does the same: cancel_later one?"
            return done

        @self._agent.tool
        async def cancel_later(ctx: RunContext[Turn], id: int) -> str:
            """Cancel something scheduled, all its repeats too. The owner can cancel any; on your own, only what
            was scheduled in this thread (a repeat you're woken by, once it has done its job). Then tell them."""
            job, event = schedule.get(id), ctx.deps.event
            if job and not event.from_owner and job.thread != ctx.deps.thread.id:
                return f"#{id} was scheduled in another conversation: only the owner can cancel it."
            if not job or not schedule.cancel(id):
                return f"Nothing scheduled as #{id} (it has run, or was cancelled)."
            if isinstance(event, Scheduled) and event.job.id == id:
                ctx.deps.stopped = True  # it ends itself: this run's words are its one report
            return f"Cancelled #{id}" + (f": no more of its {job.every} repeats." if job.every else ".")

        @self._agent.tool
        async def note_progress(ctx: RunContext[Turn], progress: str) -> str:
            """In a scheduled run: set the line the owner's panel shows beside it, live ("Still 3 of 7, next check
            13:45"). Not a message: nothing is sent. Use it as a long run goes, and for a repeat's no-change runs."""
            if not isinstance(event := ctx.deps.event, Scheduled):
                return "Only a scheduled run has an entry to note progress on."
            schedule.note(event.job.id, progress[:300])
            return "Noted on the panel."

        if coder:

            @self._agent.tool
            async def improve(
                ctx: RunContext[Turn], request: str, pr: int | None = None, report_via: str | None = None
            ) -> str:
                """Change Archangel itself, when the owner asks for a new ability or a fix ("add a Telegram channel"),
                or ask why it does something: Claude Code works on its code (the archangel repo on GitHub, README
                included; never a device) in the background (often 10-20 minutes)
                and opens a PR for the owner to merge, or answers. `pr`: carry on that PR instead ("no, make it
                shorter"). The repo is public: write `request` with nothing about the owner's life (no names, places,
                numbers, accounts); say what to build or find out. `report_via` as for start_task."""
                if not ctx.deps.event.owner_asked:
                    return "Only the owner can ask for changes to Archangel. Ask them."
                return start(ctx, request, report_via, "code", pr)

            @self._agent.tool
            async def merge(ctx: RunContext[Turn], pr: int) -> str:
                """Merge an improvement's PR, which deploys it (Archangel restarts): only when the owner says so."""
                if not ctx.deps.event.owner_asked:
                    return "Only the owner can merge a change. Ask them."
                try:
                    merged = await coder.merge(pr)
                except Exception as error:  # GitHub; the conversation goes on
                    log.exception("Merge failed")
                    return f"Couldn't merge it: {error}"
                # The deploy restarts Archangel: the owner should know what it cuts off.
                running = [t for t in tasks.list() if t.status in (Status.QUEUED, Status.RUNNING)]
                cut = [f"#{t.id} ({t.kind}): {t.goal}" for t in running if t.kind != "code"]
                kept = [f"#{t.id}: {t.goal}" for t in running if t.kind == "code"]
                if cut:
                    merged += "\nRunning now, so cut off by the deploy (reported interrupted):\n" + "\n".join(cut)
                if kept:
                    merged += "\nCode tasks running now; their GitHub runs carry on, and are picked up after:\n"
                    merged += "\n".join(kept)
                return merged

        @self._agent.tool
        async def hang_up(ctx: RunContext[Turn]) -> str:
            """On a call, hang up once your reply is said: they've said bye, or asked you to."""
            ctx.deps.ends = True
            return "It hangs up after your reply."

        @self._agent.tool
        async def send(ctx: RunContext[Turn], channel: str, text: str, screenshot: bool = False) -> str:
            """Message the owner on another channel, e.g. results they asked to get by email.

            Your reply goes where you're talking now regardless; use this only when they want it there too, or for
            what this channel can't carry, never to say again what you've said here. `screenshot` attaches
            the screen you were just shown, e.g. texting it to the owner while on a call. Write it as
            `writing_style` says for that channel: the style above is for where you're talking now.
            """
            if not (to := gateway.owner(channel)):
                return no_channel(channel)
            if channel == ctx.deps.event.reply_to.channel and not screenshot:  # or the owner gets it twice
                return f"Your reply already goes via {channel}: say it there."
            images = ctx.deps.event.attachments() if screenshot else ()
            if screenshot and not images:
                return "There's no screenshot to send."
            await gateway.send(Message(to, (Text(text), *images), thread=ctx.deps.thread.id))
            return f"Sent via {channel}."

        @self._agent.tool_plain
        async def remember(what: str) -> str:
            """The owner asked you to remember something lasting about them ("remember I hate morning flights"):
            their words. Kept from now on, everywhere."""
            twin.remember(f"remember {what}")
            return "Noting it."

        @self._agent.tool_plain
        async def forget(what: str) -> str:
            """The owner asked you to forget something you'd kept about them: their words."""
            twin.remember(f"forget {what}")
            return "Forgetting it."

    async def wake(self, job: Job) -> None:
        """Something scheduled is due: handled with the task its previous run started, to carry on from."""
        await self.handle(Scheduled(job, self._store.task(job.last_task) if job.last_task else None))

    async def handle(self, event: Event) -> None:
        async with self._lock:
            with activity.acting("orchestrator"):
                # Both model calls, so side by side: which thread it's in, and what the twin knows that bears on it.
                route, found = await asyncio.gather(self._threads.route(event), self._hear(event))
                thread = route.thread
                if isinstance(event, OwnerMessage) and event.line:
                    self._store.file_line(event.line, thread.id)
                # Taken once, not before each model call: rebuilt after start_task, the list shows the new task as if
                # it had been there all along, and the model apologises for starting a duplicate.
                turn = Turn(event, thread, await self._situation(event, thread, found))
                try:
                    messages = self._threads.history(thread)
                    log.debug(
                        "in thread #%d (%d prior messages): %s", thread.id, len(messages), describe(event.prompt())
                    )
                    result = await logs.run(self._agent, prompt(event.prompt()), deps=turn, message_history=messages)
                    self._threads.save(route, result.all_messages())
                    log.debug("out to %s: %s", event.reply_to, result.output)
                    parts = (Text(result.output), *event.attachments()) if result.output else ()
                except Exception as error:
                    log.exception("Failed to handle: %s", describe(event.prompt()))
                    parts = (Text(event.fallback(error)),)
                # A repeat waiting for something reports once: when it ends (the condition met, or its last run). Any
                # other run is silent, whatever the model wrote, so a "no change yet" never reaches the owner.
                if isinstance(event, Scheduled) and event.job.every and not event.job.last and not turn.stopped:
                    parts = ()
                reply = Message(event.reply_to, parts, answering=event.from_owner, ends=turn.ends, thread=thread.id)
                await self._gateway.send(reply)

    async def _hear(self, event: Event) -> str:
        """What the twin knows that bears on what the owner said: answered knowing them, not just their top page."""
        if not event.from_owner:
            return ""
        return await self._twin.hear(" ".join(part.text for part in event.prompt() if isinstance(part, Text)))

    async def _situation(self, event: Event, thread: Thread, found: str) -> str:
        """What the event arrived to, `found` in the twin about it, and how to write the reply."""
        tasks = self._tasks.list()[::-1]
        shown = [t for t in tasks if t.status.open] + [t for t in tasks if not t.status.open][-FINISHED_TASKS_SHOWN:]
        lines = [
            f"#{t.id} [{t.status}] {'' if t.kind == 'phone' else t.kind + ': '}{t.goal}"
            + (f" → {t.report[:300]}" if t.report else "")
            + (" (report public)" if t.public else "")
            + (f" (thread #{t.thread})" if t.thread and t.thread != thread.id else "")
            for t in shown
        ]
        scheduled, quick = self._schedule.describe(), self._quick.describe()
        situation = "\n".join(
            [
                f"Now: {datetime.now(TIMEZONE):%A %-d %B %Y, %H:%M}, the owner's time.",
                # Only the top page: the model took it for all it knew, and said it didn't know their mum.
                "The top page of the owner's context twin; far more is behind its links. Ask the twin (ask_twin) "
                f"before saying you don't know something about them:\n{self._twin.root()}",
                self._threads.describe(thread),
                *([f"Quick tools, live data answered in seconds (try these first): {quick}."] if quick else []),
                f"Devices: {await self._describe_devices()}.",
                f"Channels the owner can be reached on: {self._gateway.describe()}.",
                "Connected services, by profile: "
                + (self._connectors.describe() or "none (added on the panel, under Connectors)")
                + ".",
                "Tasks when this arrived (open, then recently finished):"
                if lines
                else "Tasks when this arrived: none.",
                *lines,
                *(["Scheduled (do_later):", scheduled] if scheduled else []),
            ]
        )
        if found:
            situation += (
                "\n\nFrom the context twin (what's known about the owner, not what you can do), on what "
                f"the owner just said:\n{found}"
            )
        # The reply goes to the owner, on the channel it goes back by.
        return situation + "\n\n" + self._styles.guidance(Audience(True, via=event.reply_to.channel))

    async def _describe_devices(self) -> str:
        """Each device that has ever connected, and whether it's online now."""
        states = await asyncio.gather(*(device.state() for device in self._devices.values()))
        devices = zip(self._devices.values(), states, strict=True)
        found = [f"{device.label} ({state})" for device, state in devices if state]
        return "; ".join(found) or "none connected yet"
