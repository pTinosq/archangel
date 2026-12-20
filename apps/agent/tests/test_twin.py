import pytest
from fakes import scripted
from pydantic_ai import ModelResponse, RetryPromptPart, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from agent import activity, background
from agent.messages import Address, Message, Text
from agent.twin import QUIET, Twin
from agent.twin.graph import ROOT, Graph
from agent.twin.reader import Reader
from agent.twin.writer import Episode, Writer

SAID = "I hate morning flights"
NOTED = "Noted: no morning flights."


async def notice(writer: Writer, text: str = SAID) -> str:
    return await writer.notice(Episode(text, "chat"))


async def test_what_lasts_goes_in_the_graph_with_the_owners_words(store):
    graph = Graph(store.db)
    writer = Writer(
        scripted(
            ("add", {"name": "Travel", "page": "", "said": SAID}),
            ("add", {"name": "Flights", "page": "Never mornings.", "said": SAID}),
            ("link", {"source": ROOT, "target": "Travel", "relation": "area", "preview": "how you get around", "said": SAID}),
            ("link", {"source": "Travel", "target": "Flights", "relation": "by", "preview": "never mornings", "said": SAID}),
            note=NOTED,
        ),
        graph,
    )
    assert await notice(writer) == NOTED
    assert "→ Flights: never mornings (by)" in graph.open("Travel")
    assert (graph.history("Flights")[-1].said, graph.history("Flights")[-1].origin) == (SAID, "chat")


async def test_saying_it_noted_something_it_didnt_tells_no_one(store):
    assert await notice(Writer(scripted(note="Noted: Indian food."), Graph(store.db)), "I fancy Indian tonight") == ""


async def test_a_taken_name_goes_back_to_the_model_to_link_instead(store):
    graph = Graph(store.db)
    graph.add("Helen")
    graph.alias("Helen", "Mum")
    results = []

    def model(messages, info) -> ModelResponse:
        results.extend(p.content for p in messages[-1].parts if getattr(p, "tool_name", None) == "add")
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("add", {"name": "mum", "page": "", "said": "my mum"})])
        return ModelResponse(parts=[TextPart("Nothing.")])

    await notice(Writer(FunctionModel(model), graph), "my mum")
    assert results == ["Refused: 'mum' is already Helen: link to it, or merge."]


async def test_it_cant_finish_with_a_stale_preview(store):
    graph = Graph(store.db)
    graph.add("Flights")
    graph.link(ROOT, "Flights", "travels by", "aisle seat")
    retried = []

    def model(messages, info) -> ModelResponse:
        retried.extend(p for p in messages[-1].parts if isinstance(p, RetryPromptPart))
        calls = sum(isinstance(p, ToolCallPart) for m in messages for p in m.parts)
        if calls == 0:
            return ModelResponse(parts=[ToolCallPart("write", {"name": "Flights", "page": "Aisle. No mornings.", "said": SAID})])
        if retried and calls == 1:
            preview = {"source": ROOT, "target": "Flights", "relation": "travels by", "preview": "aisle, never mornings"}
            return ModelResponse(parts=[ToolCallPart("link", {**preview, "said": SAID})])
        return ModelResponse(parts=[TextPart(NOTED)])

    assert await notice(Writer(FunctionModel(model), graph)) == NOTED
    assert "You → Flights" in retried[0].model_response()
    assert graph.stale() == [] and graph.links_from(ROOT)[0].preview == "aisle, never mornings"


async def test_rewriting_previews_alone_is_upkeep_not_news(store):
    graph = uber_graph(store)
    graph.write("Uber", "- The cheapest ride.\n- Always 5 stars.")  # by hand, in the panel: You → Uber is stale

    def model(messages, info) -> ModelResponse:
        retried = any(isinstance(p, RetryPromptPart) for m in messages for p in m.parts)
        made = sum(isinstance(p, ToolCallPart) for m in messages for p in m.parts)
        if retried and not made:  # the stale-preview check sent it back
            preview = {"source": ROOT, "target": "Uber", "relation": "rides", "preview": "cheapest, 5 stars"}
            return ModelResponse(parts=[ToolCallPart("link", {**preview, "said": "thanks, that's all"})])
        return ModelResponse(parts=[TextPart("Nothing to add. That change is done." if made else "Nothing.")])

    assert await notice(Writer(FunctionModel(model), graph), "thanks, that's all") == ""
    assert graph.stale() == []


class FakeWriter:
    def __init__(self, note: str = NOTED):
        self.read: list[Episode] = []
        self.note = note

    async def notice(self, episode: Episode) -> str:
        self.read.append(episode)
        return self.note


def twin(store, writer: FakeWriter) -> tuple[Twin, list]:
    told = []
    owners = {"sms": Address("sms", "+44"), "panel": Address("panel", "owner")}
    graph = Graph(store.db)
    found = Twin(store, graph, Reader(scripted(note="Nothing relevant."), graph), writer, owners.get)

    async def notify(event):
        told.append(event)

    found.notify = notify
    return found, told


async def test_a_conversation_is_read_once_it_has_gone_quiet(store):
    store.add_line(Message(Address("panel", "owner"), (Text("before the twin"),)), "owner")
    writer = FakeWriter()
    found, told = twin(store, writer)
    store.add_line(Message(Address("voice", "CA1"), (Text(SAID),)), "owner")
    store.add_line(Message(Address("voice", "CA1"), (Text("Noted."),)), "archangel")
    last = store.lines()[-1].time

    await found.read_quiet(now=last + QUIET - 1)
    assert writer.read == []  # still talking

    await found.read_quiet(now=last + QUIET)
    await found.read_quiet(now=last + QUIET)  # and only once
    assert len(writer.read) == 1
    assert "Owner via voice: I hate morning flights" in writer.read[0].text
    assert "before the twin" not in writer.read[0].text
    assert "no morning flights" in told[0].text and told[0].reply_to == Address("sms", "+44")  # not ringing them


async def test_only_archangel_talking_is_nothing_to_read(store):
    writer = FakeWriter()
    found, _ = twin(store, writer)
    store.add_line(Message(Address("panel", "owner"), (Text("Your task finished."),)), "archangel")
    await found.read_quiet(now=store.lines()[-1].time + QUIET)
    assert writer.read == []


async def test_remember_is_written_at_once_and_not_announced(store):
    writer = FakeWriter()
    found, told = twin(store, writer)
    found.remember("remember my mum is Helen")
    await background.idle()
    assert writer.read == [Episode("The owner asked: remember my mum is Helen", "chat")] and told == []


def uber_graph(store) -> Graph:
    graph = Graph(store.db)
    graph.write(ROOT, "- Call him Alex.")
    graph.add("Uber", "- **Personal:** the cheapest ride.\n- Always 5 stars, never tip.")
    graph.link(ROOT, "Uber", "rides", "cheapest, 5 stars, no tip")
    return graph


async def test_a_briefing_follows_previews_and_says_only_what_bears_on_the_task(store):
    graph, seen = uber_graph(store), []

    def model(messages, info) -> ModelResponse:
        seen.append(messages[-1].parts)
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("open", {"name": "uber"})])
        return ModelResponse(parts=[TextPart("Cheapest ride; rate 5 stars; no tip.")])

    briefing = await Reader(FunctionModel(model), graph).brief("Get me an Uber home")
    assert briefing == "Cheapest ride; rate 5 stars; no tip."
    asked = seen[0][-1].content
    assert "Get me an Uber home" in asked and "→ Uber: cheapest, 5 stars, no tip (rides)" in asked  # from the root
    assert "Always 5 stars, never tip." in seen[1][-1].content  # what it opened


@pytest.mark.parametrize("note", ["Nothing relevant.", "Nothing relevant: it's only a greeting."])
async def test_nothing_relevant_explained_or_not_is_no_briefing(store, note):
    reader = Reader(scripted(note=note), uber_graph(store))
    assert await reader.brief("hi") == ""
    assert await reader.ask("Favourite colour?") == "Nothing relevant."


async def test_any_agent_can_ask_the_twin_mid_task(store):
    graph = uber_graph(store)
    found = Twin(store, graph, Reader(scripted(note="Google."), graph), FakeWriter(), {}.get)
    ask = found.tools.tools["ask_twin"].function
    assert await ask("A sign-in page: which account?") == "Google."
    assert "Call him Alex." in found.root()


async def test_a_failing_reader_leaves_the_task_unbriefed(store):
    class Broken(Reader):
        async def brief(self, goal):
            raise RuntimeError("429")

    graph = uber_graph(store)
    found = Twin(store, graph, Broken(scripted(), graph), FakeWriter(), {}.get)
    assert await found.brief("Uber home") == ""


async def test_the_cockpit_sees_who_asks_the_twin_and_what_it_opens(store):
    graph = uber_graph(store)
    reader = Reader(scripted(("open", {"name": "Uber"}), note="Cheapest ride."), graph)
    found = Twin(store, graph, reader, FakeWriter(), {}.get)
    with activity.acting("pilot"):
        await found.tools.tools["ask_twin"].function("Which ride?")
    calls = [(n.source, n.target, n.dir) for n in activity._recent if n.kind in ("agent", "twin")]
    assert calls == [
        ("pilot", "twin reader", "tx"),
        ("twin reader", "twin", "tx"),
        ("twin", "twin reader", "rx"),
        ("twin reader", "pilot", "rx"),
    ]
    assert [n.text for n in activity._recent if n.target == "twin"] == ["open Uber"]


async def test_the_writers_edits_are_calls_to_the_twin(store):
    add = ("add", {"name": "Flights", "page": "- No mornings.", "said": SAID})
    await notice(Writer(scripted(add), Graph(store.db)))
    assert [n.text for n in activity._recent if n.target == "twin"] == ["add Flights"]


async def test_a_page_written_with_its_heading_keeps_one(store):
    graph = Graph(store.db)
    add = ("add", {"name": "Flights", "page": "# Flights\n- No mornings.", "said": SAID})
    await notice(Writer(scripted(add), graph))
    assert graph.find("Flights").page == "- No mornings."


async def test_a_page_written_back_as_open_showed_it_keeps_only_the_page(store):
    graph = uber_graph(store)
    graph.add("Work")
    graph.link("Uber", "Work", "expensed to", "business rides, receipts")
    shown = graph.open("Uber").replace("never tip.", "never tip.\n- Never shared.")  # with its links and backlinks
    preview = {"source": ROOT, "target": "Uber", "relation": "rides", "preview": "cheapest, 5 stars, never shared"}
    said = "never a shared one"
    edits = ("write", {"name": "Uber", "page": shown, "said": said}), ("link", {**preview, "said": said})
    await notice(Writer(scripted(*edits), graph))
    assert graph.find("Uber").page.splitlines() == [
        "- **Personal:** the cheapest ride.",
        "- Always 5 stars, never tip.",
        "- Never shared.",
    ]
