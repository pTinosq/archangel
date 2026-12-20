"""What the eval runners share. A runner brings its world, `run()` and `check()`; this parses the arguments, loads
its `cases.toml`, runs each case `--runs` times side by side (models vary run to run, so a case is a pass rate), saves
every run to `results/<id>.json` as it finishes, and prints how they went.
"""

import argparse
import asyncio
import json
import logging
import time
import tomllib
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import pydantic_ai
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.models import Model

from agent import config

PARALLEL = 6


@dataclass
class Check:
    name: str
    passed: bool
    why: str = ""
    """The judge's reason, or what was found."""


@dataclass
class Run:
    """One run of one case; a runner's own adds what it saw."""

    case: str
    run: int
    checks: list[Check] = field(default_factory=list)
    seconds: float = 0.0
    error: str = ""

    @property
    def passed(self) -> bool:
        return not self.error and all(c.passed for c in self.checks)

    def shown(self) -> str:
        """What a failed run shows under its checks."""
        return ""

    def saved(self) -> dict:
        return {**asdict(self), "passed": self.passed}


class Verdict(BaseModel):
    criterion: str
    passed: bool
    why: str
    """One sentence."""


async def judge(model: Model, instructions: str, evidence: str, criteria: list[str]) -> list[Check]:
    """Criteria a model must weigh, a check each."""
    agent = Agent(model, output_type=list[Verdict], instructions=instructions)
    prompt = f"{evidence}\n\nCriteria, one verdict each:\n" + "\n".join(f"- {c}" for c in criteria)
    return [Check(f"judge: {v.criterion}", v.passed, v.why) for v in (await agent.run(prompt)).output]


def start(doc: str, here: Path, judged: bool = True) -> tuple[argparse.Namespace, dict]:
    """The arguments, and `cases.toml` with only the cases the filter picks."""
    parser = argparse.ArgumentParser(description=doc)
    parser.add_argument("filter", nargs="?", default="", help="only cases whose name contains this")
    parser.add_argument("--runs", type=int, default=3)
    if judged:
        parser.add_argument("--judge", default=config.model(), help="the judge's model (default ARCHANGEL_MODEL)")
    parser.add_argument("--id", default=f"{datetime.now():%Y%m%d-%H%M%S}", help="the results file's name")
    args = parser.parse_args()
    logging.getLogger("agent").setLevel(logging.ERROR)  # a model's invalid call it then fixes is part of the run
    pydantic_ai.BANNER_ENABLED = False
    spec = tomllib.loads((here / "cases.toml").read_text())
    spec["case"] = [c for c in spec["case"] if args.filter in c["name"]]
    return args, spec


async def run(
    args: argparse.Namespace,
    here: Path,
    cases: list[dict],
    kind: type[Run],
    one: Callable[[dict, Run], Awaitable[None]],
    totals: Callable[[list[Run]], str] = lambda runs: "",
    **about,
) -> None:
    """Each case `--runs` times; `one` fills in a fresh `kind`, and what it raises is the run's error. `about` (the
    models, say) goes in the results file with the arguments; `totals` adds to the last line."""
    report = {"started": time.time(), "finished": None, **about, **vars(args), "cases": cases, "results": []}
    out = here / "results" / f"{args.id}.json"
    out.parent.mkdir(exist_ok=True)

    def save() -> None:
        partial = out.with_suffix(".tmp")  # whole or not at all: the panel may be reading it
        partial.write_text(json.dumps(report, indent=1, ensure_ascii=False))
        partial.replace(out)

    limit = asyncio.Semaphore(PARALLEL)

    async def each(case: dict, number: int) -> Run:
        result = kind(case["name"], number)
        async with limit:
            try:
                await one(case, result)
            except Exception as error:
                result.error = f"{type(error).__name__}: {error}"
        report["results"].append(result.saved())
        save()
        return result

    save()
    judged = f" (judge {args.judge})" if "judge" in args else ""
    print(f"{len(cases)} cases × {args.runs} runs on {about['model']}{judged}…", flush=True)
    runs = await asyncio.gather(*(each(c, n) for c in cases for n in range(args.runs)))
    report["finished"] = time.time()
    save()

    for case in cases:
        mine = [r for r in runs if r.case == case["name"]]
        passed = sum(r.passed for r in mine)
        print(f"{'✓' if passed == len(mine) else '✗'} {passed}/{len(mine)}  {median(mine):>5}s  {case['name']}")
        for r in mine:
            if r.error:
                print(f"      error: {r.error}")
            for c in r.checks:
                if not c.passed:
                    print(f"      ✗ {c.name}" + (f": {c.why}" if c.why else ""))
            if not r.passed and (shown := r.shown()):
                print(f"        {shown}")
    print(f"\n{sum(r.passed for r in runs)}/{len(runs)} runs passed{totals(runs)}")
    print(f"Every run: {out}")


def median(runs: list[Run]) -> float:
    """Seconds, of the runs that finished."""
    done = sorted(r.seconds for r in runs if not r.error)
    return done[len(done) // 2] if done else 0.0
