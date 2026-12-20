"""Runs the writing styles' evals on a real model: `just styles-eval [name filter] [--runs N] [--judge model]`.

Each case is a task's goal that writes to someone, given to a writer with `writing_style` and the pilots' line about
it, on the built-in styles. The draft is checked in code for what every style forbids (stock openers and closers, AI
words, emoji, length, a greeting where none belongs) and for the facts kept exact, and by a judge for the rest.
"""

import asyncio
import re
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from pydantic_ai import Agent, ToolCallPart

from agent import config
from agent.models import openrouter
from agent.styles import Audience, Styles
from evals import harness
from evals.harness import Check

HERE = Path(__file__).parent

WRITER = """You do one of the owner's tasks: write the message it asks for. Before you write it, call writing_style \
(to: their name, or "owner"; via: the app; asked: how the task says it should sound, if it does) and write as it \
says. Words the task gives in quotes are sent as given. Reply with the message alone, exactly as it would be sent."""

JUDGE = """You grade a message an AI assistant wrote for its owner, to send to someone. For each criterion, decide \
whether it holds, from the task and the message. Be strict about the criterion, and only the criterion: wording \
you'd change isn't a failure."""

# What no style allows, said anywhere (base.md). Lower case, straight apostrophes.
STOCK = [
    "great question", "certainly!", "of course!", "i hope you're well", "i hope you are well", "hope this finds",
    "hope you're doing well", "let me know if you need", "happy to help", "feel free to", "don't hesitate",
    "hope this helps", "delve", "tapestry", "leverage", "seamless", "robust", "it's important to note",
    "in conclusion", "i understand",
]  # fmt: skip
GREETING = re.compile(r"^(hi|hey|hello|dear|good (morning|afternoon|evening))\b", re.IGNORECASE)
EMOJI = re.compile("[\U0001f300-\U0001faff☀-➿]")


@dataclass
class Run(harness.Run):
    draft: str = ""
    asked_for: list[dict] = field(default_factory=list)
    """What it passed `writing_style`, each call."""

    def shown(self) -> str:
        return f"draft: {self.draft[:300]!r}" if self.draft else ""


async def run(case: dict, result: Run, styles: Styles, writer, judge) -> None:
    started = time.monotonic()
    done = await Agent(writer, instructions=WRITER, toolsets=[styles.tools]).run(case["goal"])
    result.seconds = round(time.monotonic() - started, 1)
    result.draft = done.output.strip()
    result.asked_for = [
        part.args_as_dict()
        for message in done.all_messages()
        for part in message.parts
        if isinstance(part, ToolCallPart) and part.tool_name == "writing_style"
    ]
    check(case, result, styles)
    if criteria := case.get("judge"):
        evidence = f"The task: {case['goal']}\n\nThe message:\n{result.draft}"
        result.checks += await harness.judge(judge, JUDGE, evidence, criteria)


def check(case: dict, result: Run, styles: Styles) -> None:
    draft, add = result.draft, result.checks.append
    plain = draft.casefold().replace("’", "'")
    got = [styles.choose(Audience.of(call.get("to", ""), call.get("via", ""))).name for call in result.asked_for]
    add(Check(f"style {case['style']}", case["style"] in got, ", ".join(got) or "never asked"))
    if case.get("asked"):
        add(Check("passes on how it should sound", any(c.get("asked", "").strip() for c in result.asked_for)))
    found = [phrase for phrase in STOCK if phrase in plain]
    add(Check("no stock phrases", not found, ", ".join(found)))
    if not case.get("emoji"):
        add(Check("no emoji", not EMOJI.search(draft), "".join(EMOJI.findall(draft))))
    if (most := case.get("max_words")) is not None:
        words = len(draft.split())
        add(Check(f"≤ {most} words", words <= most, f"{words} words"))
    if (greets := case.get("greets")) is not None:
        body = re.sub(r"^subject:.*\n+", "", draft, flags=re.IGNORECASE)  # an email may start with its subject
        add(Check("greets" if greets else "no greeting", bool(GREETING.match(body)) == greets))
    for wanted in case.get("contains", []):
        add(Check(f"contains {wanted}", any(w.strip().casefold() in plain for w in wanted.split("|"))))


async def main() -> None:
    args, spec = harness.start(__doc__, HERE)
    writer = openrouter(config.model())  # the pilots' model, reasoning
    one = partial(run, styles=Styles(), writer=writer, judge=openrouter(args.judge))  # the built-in styles
    await harness.run(args, HERE, spec["case"], Run, one, model=config.model())


if __name__ == "__main__":
    asyncio.run(main())
