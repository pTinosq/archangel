"""Runs the twin's evals on a real model: `just twin-eval [name filter] [--runs N] [--judge model]`, or from the panel's
Evals tab.

Each case runs on a fresh copy of its graph. Plain checks are code; criteria a model must weigh go to a judge. The
results file (the Evals tab shows it as it fills) also has the graphs the cases start from, and per run its input,
answer, the writer's edits, every check, and the graph it ended with.
"""

import asyncio
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from functools import partial

from agent import config
from agent.models import openrouter
from agent.twin.graph import ROOT, Graph
from agent.twin.writer import Episode
from evals import harness
from evals.harness import Check
from evals.twin import GRAPHS, HERE, draw, load, twin

READS = ("hear", "brief", "ask")

JUDGE = """You grade one test of an AI assistant's "context twin": a graph of markdown pages about its owner, read by \
a reader agent (which briefs other agents in a few lines, or says nothing) and grown by a writer agent (which keeps \
only what's lasting about the owner and usually changes nothing). For each criterion, decide whether it holds, from \
the evidence given. Be strict about the criterion, and only the criterion: style you'd change isn't a failure."""


@dataclass
class Run(harness.Run):
    kind: str = ""
    """hear, brief or ask: how the reader was asked; "" if only the writer ran."""
    input: str = ""
    answer: str = ""
    opened: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    changes: list[dict] = field(default_factory=list)
    graph: dict = field(default_factory=dict)
    """The graph afterwards."""

    def shown(self) -> str:
        return f"answer: {self.answer[:300]!r}" if self.answer else ""


async def run(case: dict, result: Run, judge) -> None:
    started = time.monotonic()
    graph, reader, writer = twin(sqlite3.connect(":memory:"), GRAPHS / f"{case.get('graph', 'alex')}.toml")
    before, nodes_before = len(graph.history()), len(graph.nodes())
    for said in case.get("say", []):
        result.notes.append(await writer.notice(Episode(said, "chat")))
    changes = graph.history()[: len(graph.history()) - before][::-1]
    result.changes = [
        {"node": c.node, "what": c.what, "before": c.before, "after": c.after, "said": c.said} for c in changes
    ]

    if kind := next((k for k in READS if k in case), ""):
        graph.opened.clear()
        result.kind, result.input = kind, case[kind]
        result.answer = await getattr(reader, kind)(case[kind])
        result.opened = graph.opened[1:] if graph.opened[:1] == [ROOT] else graph.opened  # the root comes free
    result.seconds = round(time.monotonic() - started, 1)
    result.graph = shape(graph)
    check(case, result, len(graph.nodes()) - nodes_before, graph)

    if criteria := case.get("judge"):
        evidence = [
            f"Today is {date.today():%A %d %B %Y}.",
            f"The owner said (to the writer, in order): {case['say']}" if case.get("say") else "",
            f"The writer's changes: {_changes(result) or 'none'}" if case.get("say") else "",
            f"The reader was given ({kind}): {result.input}\nIts answer: {result.answer or '(nothing relevant)'}"
            if kind
            else "",
            f"The graph afterwards:\n{draw(graph)}",
        ]
        result.checks += await harness.judge(judge, JUDGE, "\n\n".join(part for part in evidence if part), criteria)


def check(case: dict, result: Run, new_nodes: int, graph: Graph) -> None:
    answer, add = result.answer.casefold(), result.checks.append
    for wanted in case.get("include", []):
        add(Check(f"includes {wanted}", any(w.strip().casefold() in answer for w in wanted.split("|"))))
    for unwanted in case.get("exclude", []):
        add(Check(f"excludes {unwanted}", unwanted.casefold() not in answer))
    if case.get("nothing"):
        add(Check("says nothing", result.answer == ""))
    if (most := case.get("opens_at_most")) is not None:
        add(Check(f"opens ≤ {most}", len(result.opened) <= most, f"opened {len(result.opened)}"))
    if case.get("unchanged"):
        add(Check("unchanged", not result.changes, f"{len(result.changes)} edits"))
    if (most := case.get("new_nodes_at_most")) is not None:
        add(Check(f"new nodes ≤ {most}", new_nodes <= most, f"added {new_nodes}"))
    if case.get("say"):  # open() gives each page its heading; one written into the page doubles it
        headed = [n.name for n in graph.nodes() if n.page.lstrip().startswith("#")]
        add(Check("pages without headings", not headed, ", ".join(headed)))


def shape(graph: Graph) -> dict:
    """The graph as the panel draws it."""
    return {
        "nodes": [{"name": n.name, "page": n.page, "aliases": list(n.aliases)} for n in graph.nodes()],
        "links": [asdict(link) for link in graph.links()],
    }


def _changes(result: Run) -> list[str]:
    return [f"{c['node']}: {c['what']}: {c['before']!r} → {c['after']!r}" for c in result.changes]


async def main() -> None:
    args, spec = harness.start(__doc__, HERE)
    graphs = {}
    for name in {c.get("graph", "alex") for c in spec["case"]}:
        load(start := Graph(sqlite3.connect(":memory:")), GRAPHS / f"{name}.toml")
        graphs[name] = shape(start)
    one = partial(run, judge=openrouter(args.judge))
    await harness.run(
        args, HERE, spec["case"], Run, one, model=config.model(), reader=config.chat_model(), graphs=graphs
    )


if __name__ == "__main__":
    asyncio.run(main())
