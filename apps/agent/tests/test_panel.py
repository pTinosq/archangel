import base64
import json
import time

from fakes import panel, request, tasks

from agent import activity, background, web
from agent.channels.login import GitHub
from agent.channels.panel import MAX_IMAGE_BYTES, PanelChannel, _events
from agent.messages import Address, Image, Message, Text
from agent.prompts import Prompts
from agent.schedule import Schedule
from agent.threads.store import ThreadStore
from agent.twin.graph import ROOT, Graph
from agent.web import Web

PUBLIC = "http://archangel.up.railway.app"  # where a stranger would find the panel


async def test_messages_go_to_the_conversation(store):
    delivered = []
    app = panel(store, delivered=delivered)
    assert (await request(app, "POST", "/api/messages", json={"text": "hi"})).status_code == 200
    assert delivered == [Message(PanelChannel.owner, (Text("hi"),))]


async def test_pictures_go_to_the_conversation_with_or_without_text(store):
    delivered = []
    app = panel(store, delivered=delivered)
    png = b"\x89PNG fake"
    picture = {"data": base64.b64encode(png).decode(), "media_type": "image/png"}
    with_text = {"text": "what's this?", "images": [picture]}
    assert (await request(app, "POST", "/api/messages", json=with_text)).status_code == 200
    assert (await request(app, "POST", "/api/messages", json={"images": [picture]})).status_code == 200
    assert [m.parts for m in delivered] == [
        (Image(png, "image/png"), Text("what's this?")),
        (Image(png, "image/png"),),
    ]


async def test_pictures_are_checked(store):
    delivered = []
    app = panel(store, delivered=delivered)

    async def send(**picture) -> int:
        return (await request(app, "POST", "/api/messages", json={"images": [picture]})).status_code

    assert await send(data=base64.b64encode(b"x" * (MAX_IMAGE_BYTES + 1)).decode(), media_type="image/png") == 413
    assert await send(data=base64.b64encode(b"<svg/>").decode(), media_type="image/svg+xml") == 422
    assert (await request(app, "POST", "/api/messages", json={"text": " "})).status_code == 400
    assert delivered == []


async def test_transcript_and_its_images(store):
    store.add_line(Message(Address("cli", "local"), (Text("hi"),)), "owner")
    app = panel(store)

    [line] = (await request(app, "GET", "/api/transcript")).json()
    assert (line["channel"], line["sender"], line["text"]) == ("cli", "owner", "hi")
    assert (await request(app, "GET", f"/api/transcript?after={line['id']}")).json() == []


async def test_tasks_steps_and_screens(store):
    tasks(store).start("post hello", Address("cli", "local"))
    await background.idle()
    app = panel(store)

    [task] = (await request(app, "GET", "/api/tasks")).json()
    assert (task["goal"], task["status"], task["open"], task["report_to"]["channel"]) == (
        "post hello",
        "needs approval",
        True,
        "cli",
    )
    assert "run" not in task  # the sub-agent's history stays here
    first, waiting = (await request(app, "GET", "/api/tasks/1/steps")).json()
    screen = await request(app, "GET", f"/api/images/{first['screen']}")
    assert (screen.content, screen.headers["content-type"]) == (b"jpg", "image/jpeg")
    assert waiting["screen"] is None
    assert (await request(app, "GET", "/api/images/nope.jpg")).status_code == 404


async def test_prompts_edit_and_reset(store):
    prompts = Prompts(store)
    app = panel(store, prompts=prompts)
    edited = (await request(app, "PUT", "/api/prompts/guard", json={"text": "Always ask."})).json()
    assert edited["text"] == "Always ask." != edited["default"]
    assert prompts.live("guard")() == "Always ask."
    assert Prompts(store)["guard"] == "Always ask."  # survives a restart

    reset = (await request(app, "DELETE", "/api/prompts/guard")).json()
    assert reset["text"] == reset["default"] == prompts["guard"]
    assert (await request(app, "PUT", "/api/prompts/nope", json={"text": "x"})).status_code == 404


async def test_refuses_other_hosts(store):
    # A page on evil.example resolving to 127.0.0.1 still sends its own Host.
    assert (await request(panel(store), "GET", "http://evil.example/api/tasks")).status_code == 400


async def test_public_only_behind_sign_in(store):
    public = panel(store, GitHub("id", "secret", "owner"))
    assert (await request(public, "GET", f"{PUBLIC}/api/tasks")).status_code == 401
    assert (await request(public, "GET", f"{PUBLIC}/health")).status_code == 200


async def test_other_addresses_send_the_browser_to_the_one_address(store):
    public = panel(store, GitHub("id", "secret", "owner"), "https://archangel.example.com")
    old = "http://agent-production-1234.up.railway.app"
    moved = await request(public, "GET", f"{old}/reports/3?x=1")
    assert (moved.status_code, moved.headers["location"]) == (307, "https://archangel.example.com/reports/3?x=1")
    assert (await request(public, "GET", f"{old}/health")).status_code == 200  # the health check isn't moved
    assert (await request(public, "POST", f"{old}/twilio/sms")).status_code != 307  # nor Twilio's webhooks
    there = await request(public, "GET", "http://archangel.example.com/reports/3")
    assert there.headers["location"].startswith("/auth/login")


async def test_serves_the_built_app_at_each_of_its_pages(store, tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<h1>panel</h1>")
    monkeypatch.setattr(web, "DIST", tmp_path)
    app = panel(store)
    browser = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    assert (await request(app, "GET", "/")).text == "<h1>panel</h1>"
    assert (await request(app, "GET", "/tasks/12", headers=browser)).text == "<h1>panel</h1>"  # the app finds its page
    assert (await request(app, "GET", "/evals", headers=browser)).text == "<h1>panel</h1>"
    assert (await request(app, "GET", "/tasks/12")).status_code == 404  # not a browser asking for a page
    assert (await request(app, "GET", "/api/tasks", headers=browser)).json() == []
    assert (await request(app, "GET", "/api/nothing", headers=browser)).status_code == 404
    assert (await request(app, "GET", "/reports/9", headers=browser)).status_code == 404  # a real route's own answer
    assert (await request(app, "POST", "/tasks/12", headers=browser)).status_code == 405


async def test_activity_streams_as_server_sent_events():
    activity.hop("gateway", "message", "hi", source="cli")
    events = _events(PanelChannel(None, None, None, None, None, None, None, Web()))
    line = await anext(events)
    await events.aclose()

    assert line.startswith("data: ") and line.endswith("\n\n")
    notice = json.loads(line.removeprefix("data: "))
    assert (notice["source"], notice["target"], notice["text"]) == ("cli", "gateway", "hi")


async def test_research_reports_are_pages_that_run_nothing(store):
    tasks(store).start("the best funds", Address("cli", "local"), "research")
    await background.idle()
    app = panel(store)

    [task] = (await request(app, "GET", "/api/tasks")).json()
    assert (task["kind"], task["page"]) == ("research", True)
    page = await request(app, "GET", "/reports/1")
    assert "<p>All about the best funds.</p>" in page.text
    assert page.headers["content-security-policy"].startswith("default-src 'none'")
    assert (await request(app, "GET", "/reports/2")).status_code == 404

    # Its download menu: plain HTML, added as it's served, so the stored page stays the one source.
    menu = '<a href="/reports/1/download.pdf">PDF</a><a href="/reports/1/download.md">Markdown</a></nav></details>'
    assert '<details class="downloads">' in page.text and menu in page.text and "<script" not in page.text
    assert "downloads" not in store.page(1)


async def test_a_report_downloads_as_pdf_or_markdown(store):
    tasks(store).start("the best funds", Address("cli", "local"), "research")
    await background.idle()
    app = panel(store)

    pdf = await request(app, "GET", "/reports/1/download.pdf")
    assert (pdf.headers["content-type"], pdf.content[:5]) == ("application/pdf", b"%PDF-")
    assert pdf.headers["content-disposition"] == 'attachment; filename="the-best-funds.pdf"'
    assert "private" in pdf.headers["cache-control"]
    markdown = await request(app, "GET", "/reports/1/download.md")
    assert markdown.headers["content-type"] == "text/markdown; charset=utf-8"
    assert markdown.text.startswith("# the best funds\n") and "\n\nAll about the best funds.\n" in markdown.text
    assert (await request(app, "GET", "/reports/1/download.docx")).status_code == 404
    assert (await request(app, "GET", "/reports/2/download.pdf")).status_code == 404


async def test_a_report_opens_for_anyone_only_once_made_public(store):
    started = tasks(store)
    started.start("the best funds", Address("cli", "local"), "research")
    started.start("open WhatsApp", Address("cli", "local"))
    await background.idle()
    public = panel(store, GitHub("id", "secret", "owner"))

    async def stranger(path: str) -> int:
        return (await request(public, "GET", f"{PUBLIC}{path}")).status_code

    async def report() -> set[int]:
        """The page and its downloads, which open together."""
        return {await stranger(path) for path in ("/reports/1", "/reports/1/download.pdf", "/reports/1/download.md")}

    assert await report() == {307}  # to sign in

    store.make_public(1, True)
    assert (await report(), await stranger("/api/tasks")) == ({200}, 401)

    local = panel(store)
    assert (await request(local, "PUT", "/api/tasks/1/public", json={"public": False})).json() == {"public": False}
    assert await report() == {307}
    assert (await request(local, "GET", "/api/tasks")).json()[-1]["public"] is False
    no_report = await request(local, "PUT", "/api/tasks/2/public", json={"public": True})
    assert no_report.status_code == 404


async def test_quick_tools_are_listed_switched_and_set_from_the_panel(store):
    app = panel(store)
    listed = {t["name"]: t for t in (await request(app, "GET", "/api/tools")).json()}
    assert list(listed) == ["tfl", "weather", "currency", "dates", "inbox"]
    assert listed["tfl"]["enabled"] and listed["tfl"]["active"] and listed["tfl"]["about"]

    changed = await request(app, "PUT", "/api/tools/tfl", json={"enabled": False, "settings": {"app_key": "k3y"}})
    tfl = changed.json()[0]
    assert (tfl["enabled"], tfl["active"]) == (False, False)
    assert tfl["settings"][0] | {"label": ""} == {
        "key": "app_key", "label": "", "secret": True, "required": False, "set": True, "value": "",
    }
    assert "k3y" not in changed.text
    assert store.tools()["tfl"]["settings"] == {"app_key": "k3y"}

    again = (await request(app, "PUT", "/api/tools/tfl", json={"enabled": True})).json()[0]  # on again, its key kept
    assert again["active"] and again["settings"][0]["set"]

    assert (await request(app, "PUT", "/api/tools/nothing", json={"enabled": True})).status_code == 404
    assert (await request(app, "PUT", "/api/tools/tfl", json={"settings": {"colour": "red"}})).status_code == 400


async def test_connectors_are_added_and_listed_without_their_secrets(store):
    app = panel(store)
    added = await request(app, "POST", "/api/connectors", json={"kind": "google", "settings": {"client_id": "id"}})
    assert added.status_code == 400  # no client secret

    services = (await request(app, "GET", "/api/connectors")).json()["services"]
    assert "http://localhost/connectors/callback" in services[0]["help"]
    settings = {"client_id": "id", "client_secret": "secret"}
    work = {"kind": "google", "settings": settings, "profile": "work"}
    added = await request(app, "POST", "/api/connectors", json=work)
    assert added.json().startswith("https://accounts.google.com/")

    listed = (await request(app, "GET", "/api/connectors")).json()
    assert listed["connectors"] == [
        {"name": "work_google", "title": "Gmail and Calendar", "account": "", "profile": "work", "signed_in": False}
    ]
    assert "secret" not in json.dumps(listed["connectors"])

    assert "Not connected" in (await request(app, "GET", "/connectors/callback?state=unknown&code=x")).text
    await request(app, "DELETE", "/api/connectors/work_google")
    assert (await request(app, "GET", "/api/connectors")).json()["connectors"] == []


async def test_the_twin_shows_its_graph_and_takes_the_owners_edits(store):
    app = panel(store)
    graph = Graph(store.db)
    graph.add("Flights", "Aisle seat.")
    graph.link(ROOT, "Flights", "travels by", "aisle seat")

    whole = (await request(app, "GET", "/api/twin")).json()
    assert {n["name"]: n["router"] for n in whole["nodes"]} == {ROOT: True, "Flights": False}
    assert whole["links"] == [
        {"source": ROOT, "target": "Flights", "relation": "travels by", "preview": "aisle seat", "stale": False}
    ]

    edit = {"page": "Aisle. No mornings."}
    assert (await request(app, "PUT", "/api/twin/nodes/flights", json=edit)).status_code == 200
    node = (await request(app, "GET", "/api/twin/nodes/Flights")).json()
    assert node["page"] == "Aisle. No mornings." and node["to"][0]["stale"]  # the writer rewrites it next run
    assert node["history"][0]["origin"] == "panel"

    assert (await request(app, "DELETE", f"/api/twin/nodes/{ROOT}")).status_code == 400
    assert (await request(app, "DELETE", "/api/twin/nodes/Flights")).status_code == 200
    assert (await request(app, "GET", "/api/twin/nodes/Flights")).status_code == 404


async def test_the_owner_can_build_the_twin_by_hand(store):
    app = panel(store)
    graph = Graph(store.db)
    assert (await request(app, "POST", "/api/twin/nodes", json={"name": "Mom"})).status_code == 200
    taken = await request(app, "POST", "/api/twin/nodes", json={"name": "mom"})
    assert (taken.status_code, taken.json()["detail"]) == (400, "'mom' is already Mom: link to it, or merge.")

    assert (await request(app, "PUT", "/api/twin/nodes/Mom/name", json={"name": "Helen"})).status_code == 200
    assert (await request(app, "POST", "/api/twin/nodes/Helen/aliases", json={"name": "Mum"})).status_code == 200
    assert graph.find("mum").name == "Helen"
    assert (await request(app, "DELETE", "/api/twin/aliases/Helen")).status_code == 400  # her name, not an alias
    assert (await request(app, "DELETE", "/api/twin/aliases/Mum")).status_code == 200 and graph.find("Mum") is None

    link = {"source": ROOT, "target": "Helen", "relation": "mother", "preview": "birthday 14 May"}
    assert (await request(app, "PUT", "/api/twin/links", json=link)).status_code == 200
    relinked = {**link, "preview": "birthday 14 May, lilies"}
    assert (await request(app, "PUT", "/api/twin/links", json=relinked)).status_code == 200
    assert [(l.relation, l.preview) for l in graph.links()] == [("mother", "birthday 14 May, lilies")]
    unlinked = await request(app, "DELETE", "/api/twin/links", params={"source": ROOT, "target": "Helen"})
    assert unlinked.status_code == 200
    assert graph.links() == []
    to_itself = {**link, "target": ROOT}
    assert (await request(app, "PUT", "/api/twin/links", json=to_itself)).status_code == 400


async def test_the_twins_evals_are_shown_locally_only(store, tmp_path, monkeypatch):
    from agent import evals_tab

    monkeypatch.setattr(evals_tab, "RESULTS", tmp_path)
    report = {"id": "1", "started": 0, "finished": 1, "model": "m", "filter": "", "runs": 2, "cases": [{}, {}]}
    (tmp_path / "1.json").write_text(json.dumps({**report, "results": [{"passed": True}, {"passed": False}]}))
    app = panel(store)
    [summary] = (await request(app, "GET", "/api/evals")).json()["results"]
    assert (summary["total"], summary["done"], summary["passed"]) == (4, 2, 1)
    assert (await request(app, "GET", "/api/evals/1")).json()["model"] == "m"
    assert (await request(app, "GET", "/api/evals/..%2Fsecrets")).status_code == 404

    public = panel(store, GitHub("id", "secret", "owner"))
    assert (await request(public, "GET", "/api/evals")).status_code != 200


async def test_threads_with_what_was_said_in_them_and_their_tasks(store):
    app, threads = panel(store), ThreadStore(store.db)
    flights, other = threads.new("Flights to India"), threads.new("Other")
    store.add_line(Message(Address("sms", "+44"), (Text("flights to Delhi?"),), thread=flights.id), "owner")
    store.add_line(Message(Address("sms", "+44"), (Text("elsewhere"),), thread=other.id), "owner")
    store.add_task("Find flights to Delhi", Address("sms", "+44"), "research", thread=flights.id)

    listed = (await request(app, "GET", "/api/threads")).json()
    assert [(t["id"], t["title"], t["open"]) for t in listed] == [
        (other.id, "Other", True),
        (flights.id, "Flights to India", True),
    ]
    one = (await request(app, "GET", f"/api/threads/{flights.id}")).json()
    assert [line["text"] for line in one["lines"]] == ["flights to Delhi?"]
    assert [(task["goal"], task["thread"]) for task in one["tasks"]] == [("Find flights to Delhi", flights.id)]
    assert (await request(app, "GET", "/api/threads/99")).status_code == 404


async def test_what_is_said_in_a_chosen_thread_goes_there_unrouted(store):
    delivered = []
    app = panel(store, delivered=delivered)
    flights = ThreadStore(store.db).new("Flights")
    assert (await request(app, "POST", "/api/messages", json={"text": "hi", "thread": flights.id})).status_code == 200
    assert (await request(app, "POST", "/api/messages", json={"text": "elsewhere"})).status_code == 200
    assert [(m.text, m.thread) for m in delivered] == [("hi", flights.id), ("elsewhere", None)]
    assert (await request(app, "POST", "/api/messages", json={"text": "x", "thread": 99})).status_code == 404


async def test_what_s_scheduled_soonest_first(store):
    app, schedule = panel(store), Schedule(store.db)
    sms = Address("sms", "owner")
    schedule.add(2_000_000_000, "Ring them with the weather", "every weekday at 7 call me", sms, 3, "0 7 * * 1-5")
    schedule.add(1_900_000_000, "Text them: call Sam", "", sms, None)
    jobs = (await request(app, "GET", "/api/schedule")).json()
    assert [(j["id"], j["due"], j["said"], j["every"], j["report_to"]["channel"], j["thread"]) for j in jobs] == [
        (2, 1_900_000_000, "", "", "sms", None),
        (1, 2_000_000_000, "every weekday at 7 call me", "0 7 * * 1-5", "sms", 3),
    ]


async def test_what_s_running_and_since_when(store, monkeypatch):
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "b64e71c701f55fa50519b9e0db1e538ecd444")
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_MESSAGE", "Add Telegram\n\nThe owner can text it on Telegram.")
    running = (await request(panel(store), "GET", "/api/version")).json()
    assert (running["commit"], running["message"]) == ("b64e71c", "Add Telegram")
    assert running["started"] <= time.time()
