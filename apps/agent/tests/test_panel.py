import asyncio
import base64
import json
import tempfile
import time
from pathlib import Path

import httpx
from fakes import FakeHelper, FakePilot, FakeReporter, FakeResearcher, FakeSummariser, threads

from agent import activity, background, web
from agent.channels import panel
from agent.channels.login import GitHub
from agent.channels.panel import MAX_IMAGE_BYTES, PanelChannel
from agent.connectors import Connectors
from agent.messages import Address, Image, Message, Text
from agent.prompts import Prompts
from agent.schedule import Schedule
from agent.store import Store
from agent.tasks import Tasks
from agent.tools import Tools
from agent.twin.graph import ROOT, Graph
from agent.web import Web


class Panel:
    def __init__(self, store: Store, github: GitHub | None = None, address: str | None = None):
        self.store = store
        self.prompts = Prompts(store)
        self.web = Web(github, address=address)
        self.connectors = Connectors(store, "http://localhost", Path(tempfile.mkdtemp()))
        self.summariser = FakeSummariser()
        self.control = threads(store, summariser=self.summariser)
        self.threads = self.control.store
        self.schedule = Schedule(store.db)
        self.tools = Tools(store, httpx.AsyncClient())
        self.channel = PanelChannel(
            store, self.prompts, self.connectors, self.tools, Graph(store.db), self.control, self.schedule, self.web
        )
        self.delivered: list[Message] = []

    def call(self, method: str, url: str, host: str = "localhost", **kwargs) -> httpx.Response:
        async def go():
            async def deliver(message):
                self.delivered.append(message)

            self.channel._deliver = deliver
            transport = httpx.ASGITransport(self.web.finish())
            async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(go())


def test_messages_go_to_the_conversation(store):
    panel = Panel(store)
    assert panel.call("POST", "/api/messages", json={"text": "hi"}).status_code == 200
    assert panel.delivered == [Message(PanelChannel.owner, (Text("hi"),))]


def test_pictures_go_to_the_conversation_with_or_without_text(store):
    panel = Panel(store)
    png = b"\x89PNG fake"
    picture = {"data": base64.b64encode(png).decode(), "media_type": "image/png"}
    assert panel.call("POST", "/api/messages", json={"text": "what's this?", "images": [picture]}).status_code == 200
    assert panel.call("POST", "/api/messages", json={"images": [picture]}).status_code == 200
    assert [m.parts for m in panel.delivered] == [
        (Image(png, "image/png"), Text("what's this?")),
        (Image(png, "image/png"),),
    ]


def test_pictures_are_checked(store):
    panel = Panel(store)

    def send(**picture) -> int:
        return panel.call("POST", "/api/messages", json={"images": [picture]}).status_code

    assert send(data=base64.b64encode(b"x" * (MAX_IMAGE_BYTES + 1)).decode(), media_type="image/png") == 413
    assert send(data=base64.b64encode(b"<svg/>").decode(), media_type="image/svg+xml") == 422
    assert panel.call("POST", "/api/messages", json={"text": " "}).status_code == 400
    assert panel.delivered == []


def test_transcript_and_its_images(store):
    store.add_line(Message(Address("cli", "local"), (Text("hi"),)), "owner")
    panel = Panel(store)

    [line] = panel.call("GET", "/api/transcript").json()
    assert (line["channel"], line["sender"], line["text"]) == ("cli", "owner", "hi")
    assert panel.call("GET", f"/api/transcript?after={line['id']}").json() == []


def test_tasks_steps_and_screens(store):
    async def start():
        tasks = Tasks(store, {"phone": FakePilot()}, FakeResearcher(), FakeReporter(), FakeHelper())
        tasks.start("post hello", Address("cli", "local"))
        await background.idle()

    asyncio.run(start())
    panel = Panel(store)

    [task] = panel.call("GET", "/api/tasks").json()
    assert (task["goal"], task["status"], task["open"], task["reportTo"]) == (
        "post hello",
        "needs approval",
        True,
        "cli",
    )
    first, waiting = panel.call("GET", "/api/tasks/1/steps").json()
    screen = panel.call("GET", f"/api/images/{first['screen']}")
    assert (screen.content, screen.headers["content-type"]) == (b"jpg", "image/jpeg")
    assert waiting["screen"] is None
    assert panel.call("GET", "/api/images/nope.jpg").status_code == 404


def test_prompts_edit_and_reset(store):
    panel = Panel(store)
    edited = panel.call("PUT", "/api/prompts/guard", json={"text": "Always ask."}).json()
    assert (edited["text"], edited["edited"]) == ("Always ask.", True)
    assert panel.prompts.live("guard")() == "Always ask."
    assert Prompts(store)["guard"] == "Always ask."  # survives a restart

    reset = panel.call("DELETE", "/api/prompts/guard").json()
    assert reset["edited"] is False
    assert panel.prompts["guard"] == reset["default"]
    assert panel.call("PUT", "/api/prompts/nope", json={"text": "x"}).status_code == 404


def test_refuses_other_hosts(store):
    # A page on evil.example resolving to 127.0.0.1 still sends its own Host.
    assert Panel(store).call("GET", "/api/tasks", host="evil.example").status_code == 400


def test_public_only_behind_sign_in(store):
    public = Panel(store, GitHub("id", "secret", "owner"))
    assert public.call("GET", "/api/tasks", host="archangel.up.railway.app").status_code == 401
    assert public.call("GET", "/health", host="archangel.up.railway.app").status_code == 200


def test_other_addresses_send_the_browser_to_the_one_address(store):
    public = Panel(store, GitHub("id", "secret", "owner"), "https://archangel.example.com")
    old = "agent-production-1234.up.railway.app"
    moved = public.call("GET", "/reports/3?x=1", host=old)
    assert (moved.status_code, moved.headers["location"]) == (307, "https://archangel.example.com/reports/3?x=1")
    assert public.call("GET", "/health", host=old).status_code == 200  # the health check isn't moved
    assert public.call("POST", "/twilio/sms", host=old).status_code != 307  # nor Twilio's webhooks
    assert public.call("GET", "/reports/3", host="archangel.example.com").headers["location"].startswith("/auth/login")


def test_serves_the_built_app_at_each_of_its_pages(store, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<h1>panel</h1>")
    monkeypatch.setattr(web, "DIST", tmp_path)
    panel = Panel(store)
    browser = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    assert panel.call("GET", "/").text == "<h1>panel</h1>"
    assert panel.call("GET", "/tasks/12", headers=browser).text == "<h1>panel</h1>"  # the app finds its page
    assert panel.call("GET", "/evals", headers=browser).text == "<h1>panel</h1>"
    assert panel.call("GET", "/tasks/12").status_code == 404  # not a browser asking for a page
    assert panel.call("GET", "/api/tasks", headers=browser).json() == []
    assert panel.call("GET", "/api/nothing", headers=browser).status_code == 404
    assert panel.call("GET", "/reports/9", headers=browser).status_code == 404  # a real route's own answer
    assert panel.call("POST", "/tasks/12", headers=browser).status_code == 405


def test_activity_streams_as_server_sent_events():
    activity.hop("gateway", "message", "hi", source="cli")

    async def first():
        events = panel._events(PanelChannel(None, None, None, None, None, None, None, Web()))
        line = await anext(events)
        await events.aclose()
        return line

    line = asyncio.run(first())
    assert line.startswith("data: ") and line.endswith("\n\n")
    notice = json.loads(line.removeprefix("data: "))
    assert (notice["source"], notice["target"], notice["text"]) == ("cli", "gateway", "hi")


def test_research_reports_are_pages_that_run_nothing(store):
    async def start():
        tasks = Tasks(store, {"phone": FakePilot()}, FakeResearcher(), FakeReporter(), FakeHelper())
        tasks.start("the best funds", Address("cli", "local"), "research")
        await background.idle()

    asyncio.run(start())
    panel = Panel(store)

    [task] = panel.call("GET", "/api/tasks").json()
    assert (task["kind"], task["page"]) == ("research", True)
    page = panel.call("GET", "/reports/1")
    assert "<p>All about the best funds.</p>" in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert panel.call("GET", "/reports/2").status_code == 404


def test_a_report_opens_for_anyone_only_once_made_public(store):
    async def start():
        tasks = Tasks(store, {"phone": FakePilot()}, FakeResearcher(), FakeReporter(), FakeHelper())
        tasks.start("the best funds", Address("cli", "local"), "research")
        tasks.start("open WhatsApp", Address("cli", "local"))
        await background.idle()

    asyncio.run(start())
    panel = Panel(store, GitHub("id", "secret", "owner"))
    stranger = lambda url: panel.call("GET", url, host="archangel.up.railway.app").status_code  # noqa: E731
    assert stranger("/reports/1") == 307  # to sign in

    store.make_public(1, True)
    assert (stranger("/reports/1"), stranger("/api/tasks")) == (200, 401)

    local = Panel(store)
    assert local.call("PUT", "/api/tasks/1/public", json={"public": False}).json() == {"public": False}
    assert stranger("/reports/1") == 307
    assert local.call("GET", "/api/tasks").json()[-1]["public"] is False
    assert local.call("PUT", "/api/tasks/2/public", json={"public": True}).status_code == 404  # no report


def test_quick_tools_are_listed_switched_and_set_from_the_panel(store):
    panel = Panel(store)
    listed = {t["name"]: t for t in panel.call("GET", "/api/tools").json()}
    assert list(listed) == ["tfl", "weather", "currency", "dates", "inbox"]
    assert listed["tfl"]["enabled"] and listed["tfl"]["active"] and listed["tfl"]["about"]

    changed = panel.call("PUT", "/api/tools/tfl", json={"enabled": False, "settings": {"app_key": "k3y"}})
    tfl = changed.json()[0]
    assert (tfl["enabled"], tfl["active"]) == (False, False)
    assert tfl["settings"][0] | {"label": ""} == {
        "key": "app_key", "label": "", "secret": True, "required": False, "set": True, "value": "",
    }
    assert "k3y" not in changed.text
    assert store.tools()["tfl"]["settings"] == {"app_key": "k3y"}

    again = panel.call("PUT", "/api/tools/tfl", json={"enabled": True}).json()[0]  # on again, its key kept
    assert again["active"] and again["settings"][0]["set"]

    assert panel.call("PUT", "/api/tools/nothing", json={"enabled": True}).status_code == 404
    assert panel.call("PUT", "/api/tools/tfl", json={"settings": {"colour": "red"}}).status_code == 400


def test_connectors_are_added_and_listed_without_their_secrets(store):
    panel = Panel(store)
    added = panel.call("POST", "/api/connectors", json={"kind": "google", "settings": {"client_id": "id"}})
    assert added.status_code == 400  # no client secret

    assert "http://localhost/connectors/callback" in panel.call("GET", "/api/connectors").json()["services"][0]["help"]
    settings = {"client_id": "id", "client_secret": "secret"}
    added = panel.call("POST", "/api/connectors", json={"kind": "google", "settings": settings, "profile": "work"})
    assert added.json()["signIn"].startswith("https://accounts.google.com/")

    listed = panel.call("GET", "/api/connectors").json()
    assert listed["connectors"] == [
        {
            "name": "work_google",
            "kind": "google",
            "title": "Gmail and Calendar",
            "account": "",
            "profile": "work",
            "signedIn": False,
        }
    ]
    assert "secret" not in json.dumps(listed["connectors"])

    assert "Not connected" in panel.call("GET", "/connectors/callback?state=unknown&code=x").text
    panel.call("DELETE", "/api/connectors/work_google")
    assert panel.call("GET", "/api/connectors").json()["connectors"] == []


def test_the_twin_shows_its_graph_and_takes_the_owners_edits(store):
    found = Panel(store)
    graph = Graph(store.db)
    graph.add("Flights", "Aisle seat.")
    graph.link(ROOT, "Flights", "travels by", "aisle seat")

    whole = found.call("GET", "/api/twin").json()
    assert {n["name"]: n["router"] for n in whole["nodes"]} == {ROOT: True, "Flights": False}
    assert whole["links"] == [
        {"source": ROOT, "target": "Flights", "relation": "travels by", "preview": "aisle seat", "stale": False}
    ]

    assert found.call("PUT", "/api/twin/nodes/flights", json={"page": "Aisle. No mornings."}).status_code == 200
    node = found.call("GET", "/api/twin/nodes/Flights").json()
    assert node["page"] == "Aisle. No mornings." and node["to"][0]["stale"]  # the writer rewrites it next run
    assert node["history"][0]["origin"] == "panel"

    assert found.call("DELETE", f"/api/twin/nodes/{ROOT}").status_code == 400
    assert found.call("DELETE", "/api/twin/nodes/Flights").status_code == 200
    assert found.call("GET", "/api/twin/nodes/Flights").status_code == 404


def test_the_owner_can_build_the_twin_by_hand(store):
    found = Panel(store)
    graph = Graph(store.db)
    assert found.call("POST", "/api/twin/nodes", json={"name": "Mom"}).status_code == 200
    taken = found.call("POST", "/api/twin/nodes", json={"name": "mom"})
    assert (taken.status_code, taken.json()["detail"]) == (400, "'mom' is already Mom: link to it, or merge.")

    assert found.call("PUT", "/api/twin/nodes/Mom/name", json={"name": "Helen"}).status_code == 200
    assert found.call("POST", "/api/twin/nodes/Helen/aliases", json={"name": "Mum"}).status_code == 200
    assert graph.find("mum").name == "Helen"
    assert found.call("DELETE", "/api/twin/aliases/Helen").status_code == 400  # her name, not an alias
    assert found.call("DELETE", "/api/twin/aliases/Mum").status_code == 200 and graph.find("Mum") is None

    link = {"source": ROOT, "target": "Helen", "relation": "mother", "preview": "birthday 14 May"}
    assert found.call("PUT", "/api/twin/links", json=link).status_code == 200
    assert found.call("PUT", "/api/twin/links", json={**link, "preview": "birthday 14 May, lilies"}).status_code == 200
    assert [(l.relation, l.preview) for l in graph.links()] == [("mother", "birthday 14 May, lilies")]
    assert found.call("DELETE", "/api/twin/links", params={"source": ROOT, "target": "Helen"}).status_code == 200
    assert graph.links() == []
    assert found.call("PUT", "/api/twin/links", json={**link, "target": ROOT}).status_code == 400  # not to itself


def test_the_twins_evals_are_shown_locally_only(store, tmp_path, monkeypatch):
    from agent import evals_tab

    monkeypatch.setattr(evals_tab, "RESULTS", tmp_path)
    report = {"id": "1", "started": 0, "finished": 1, "model": "m", "filter": "", "runs": 2, "cases": [{}, {}]}
    (tmp_path / "1.json").write_text(json.dumps({**report, "results": [{"passed": True}, {"passed": False}]}))
    panel = Panel(store)
    [summary] = panel.call("GET", "/api/evals").json()["results"]
    assert (summary["total"], summary["done"], summary["passed"]) == (4, 2, 1)
    assert panel.call("GET", "/api/evals/1").json()["model"] == "m"
    assert panel.call("GET", "/api/evals/..%2Fsecrets").status_code == 404

    public = Panel(store, GitHub("id", "secret", "owner"))
    assert public.call("GET", "/api/evals").status_code != 200


def test_threads_with_what_was_said_in_them_and_their_tasks(store):
    panel = Panel(store)
    flights, other = panel.threads.new("Flights to India"), panel.threads.new("Other")
    store.add_line(Message(Address("sms", "+44"), (Text("flights to Delhi?"),), thread=flights.id), "owner")
    store.add_line(Message(Address("sms", "+44"), (Text("elsewhere"),), thread=other.id), "owner")
    store.add_task("Find flights to Delhi", Address("sms", "+44"), "research", thread=flights.id)

    listed = panel.call("GET", "/api/threads").json()
    assert [(t["id"], t["title"], t["open"]) for t in listed] == [
        (other.id, "Other", True),
        (flights.id, "Flights to India", True),
    ]
    one = panel.call("GET", f"/api/threads/{flights.id}").json()
    assert [line["text"] for line in one["lines"]] == ["flights to Delhi?"]
    assert [(task["goal"], task["thread"]) for task in one["tasks"]] == [("Find flights to Delhi", flights.id)]
    assert panel.call("GET", "/api/threads/99").status_code == 404


def test_what_is_said_in_a_chosen_thread_goes_there_unrouted(store):
    panel = Panel(store)
    flights = panel.threads.new("Flights")
    assert panel.call("POST", "/api/messages", json={"text": "hi", "thread": flights.id}).status_code == 200
    assert panel.call("POST", "/api/messages", json={"text": "elsewhere"}).status_code == 200
    assert [(m.text, m.thread) for m in panel.delivered] == [("hi", flights.id), ("elsewhere", None)]
    assert panel.call("POST", "/api/messages", json={"text": "x", "thread": 99}).status_code == 404


def test_what_s_scheduled_soonest_first(store):
    panel = Panel(store)
    sms = Address("sms", "owner")
    panel.schedule.add(2_000_000_000, "Ring them with the weather", "every weekday at 7 call me", sms, 3, "0 7 * * 1-5")
    panel.schedule.add(1_900_000_000, "Text them: call Sam", "", sms, None)
    assert panel.call("GET", "/api/schedule").json() == [
        {"id": 2, "due": 1_900_000_000, "what": "Text them: call Sam", "said": "", "every": "", "progress": "",
         "reportTo": "sms", "thread": None},
        {"id": 1, "due": 2_000_000_000, "what": "Ring them with the weather", "said": "every weekday at 7 call me",
         "every": "0 7 * * 1-5", "progress": "", "reportTo": "sms", "thread": 3},
    ]  # fmt: skip


def test_what_s_running_and_since_when(store, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "b64e71c701f55fa50519b9e0db1e538ecd444")
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_MESSAGE", "Add Telegram\n\nThe owner can text it on Telegram.")
    running = Panel(store).call("GET", "/api/version").json()
    assert (running["commit"], running["message"]) == ("b64e71c", "Add Telegram")
    assert running["started"] <= time.time()
