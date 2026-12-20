"""Runs the thread router's evals on a real model: `just threads-eval [name filter] [--runs N]`.

Each case starts from a fresh copy of the made-up threads, aged as `cases.toml` says.
"""

import asyncio
import sqlite3
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from pydantic_ai import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart

from agent import config
from agent.models import openrouter
from agent.threads import RECENT
from agent.threads.router import Router
from agent.threads.store import ThreadStore
from evals import harness
from evals.harness import Check

HERE = Path(__file__).parent


@dataclass
class Run(harness.Run):
    chose: str = ""
    """The key of the thread it chose, or "new" (and the new title)."""
    closes: bool = False


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def build(threads: list[dict], case: dict) -> tuple[ThreadStore, dict[int, str]]:
    """The made-up threads, oldest first, each said in (and summarised) when its age says. Returns them by id → key."""
    clock, started = Clock(), time.time()
    store = ThreadStore(sqlite3.connect(":memory:"), clock)
    keys = {}
    for spec in sorted(threads, key=_age, reverse=True):
        clock.now = started - _age(spec)
        thread = store.new(spec["title"])
        keys[thread.id] = spec["key"]
        store.save(thread.id, _turns(spec.get("turns", [])), size=500)
        if summary := spec.get("summary"):
            store.summarise(thread.id, spec["title"], summary, clock.now)
        if not spec.get("open"):
            store.close(thread.id)
    if case.get("add_to") or case.get("start"):  # said just now: the conversation is there
        clock.now = started
        if title := case.get("start"):
            id = store.new(title).id
            keys[id] = "started"
        else:
            id = next(id for id, key in keys.items() if key == case["add_to"])
        store.save(id, store.history(id) + _turns(case["add"]), size=500)
    return store, keys


async def run(case: dict, result: Run, threads: list[dict], router) -> None:
    store, keys = build(threads, case)
    started = time.monotonic()
    choice = await Router(router, store).choose(f"(via sms) {case['says']}", store.recent(RECENT))
    result.seconds = round(time.monotonic() - started, 1)
    chose = keys[choice.thread] if choice.thread else "new"
    result.chose = chose if choice.thread else f"new: {choice.title}"
    result.closes = choice.closes
    wanted = [option.strip() for option in case["thread"].split("|")]
    result.checks.append(Check(f"thread {case['thread']}", chose in wanted, f"chose {result.chose}"))
    if (closes := case.get("closes", False)) != "either":
        result.checks.append(Check("closes" if closes else "leaves it open", choice.closes == closes))


async def main() -> None:
    args, spec = harness.start(__doc__, HERE, judged=False)
    router = openrouter(config.chat_model(), think=False)  # as `__main__` makes it
    one = partial(run, threads=spec["thread"], router=router)
    await harness.run(args, HERE, spec["case"], Run, one, model=config.chat_model())


def _turns(turns: list[list]) -> list:
    """Each turn: what the owner said, Archangel's answer, then any tools it used on the way ([name, args, result])."""
    messages = []
    for said, answer, *used in turns:
        messages.append(ModelRequest.user_text_prompt(f"(via sms) {said}"))
        for n, (tool, args, result) in enumerate(used):
            messages.append(ModelResponse(parts=[ToolCallPart(tool, args, tool_call_id=f"call-{n}")]))
            messages.append(ModelRequest(parts=[ToolReturnPart(tool, result, tool_call_id=f"call-{n}")]))
        messages.append(ModelResponse(parts=[TextPart(answer)]))
    return messages


def _age(spec: dict) -> float:
    return 86400 * spec.get("days_ago", 0) + 3600 * spec.get("hours_ago", 0) + 60 * spec.get("minutes_ago", 0)


if __name__ == "__main__":
    asyncio.run(main())
