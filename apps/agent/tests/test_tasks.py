import asyncio

from fakes import FakeCoder, FakePilot, FakeReporter, FakeResearcher, tasks

from agent import background
from agent.messages import Address
from agent.runs import Answer
from agent.store import Status
from agent.tasks import Tasks

CLI = Address("cli", "local")


def _notified(tasks: Tasks) -> list[str]:
    updates = []

    async def notify(event):
        updates.append(f"#{event.task.id} {event.task.status}: {event.task.report}")

    tasks.notify = notify
    return updates


async def test_tasks_run_in_the_background_and_pause_for_the_owner(store):
    running = tasks(store)
    updates = _notified(running)

    task = running.start("Post hello", CLI)
    assert task.status == Status.QUEUED  # returned before any phone work
    await background.idle()
    assert updates == ["#1 needs approval: Approve: post it?"]
    assert store.task(1).run is not None  # resumable after a restart

    assert running.answer(1, Answer("yes", approved=True)) == "Task #1 continues."
    await background.idle()
    assert updates[-1] == "#1 done: Owner said yes."
    assert store.task(1).run is None


async def test_steps_are_recorded(store):
    tasks(store).start("Post hello", CLI)
    await background.idle()
    steps = store.steps(1)
    assert [(s.text, bool(s.screen)) for s in steps] == [
        ("Tapped the Post button.", True),
        ("needs approval: Approve: post it?", False),
    ]


async def test_all_the_owner_says_to_a_task_stays_with_it_so_its_not_asked_again(store):
    pilot = FakePilot(hold=asyncio.Event())
    running = tasks(store, pilot)
    running.start("Find flights", CLI)
    await asyncio.sleep(0)
    running.answer(1, Answer("Clear any old filters"), from_owner=True)  # while it runs
    pilot.hold.set()
    await background.idle()
    running.answer(1, Answer("Yes, clear them all", approved=True), from_owner=True)  # once it pauses
    await background.idle()
    assert pilot.said == ["Clear any old filters", "Yes, clear them all"]


async def test_only_open_tasks_take_answers(store):
    assert tasks(store).answer(7, Answer("yes")) == "Task #7 isn't open."


async def test_a_running_task_hears_the_owner(store):
    pilot = FakePilot(hold=asyncio.Event())
    running = tasks(store, pilot)
    running.start("Read the latest text", CLI)
    await asyncio.sleep(0)
    assert running.answer(1, Answer("You can tap Continue")) == "Passed on to task #1; it sees it on its next step."
    assert pilot.inbox == ["You can tap Continue"]
    pilot.hold.set()
    await background.idle()


async def test_one_task_drives_the_phone_at_a_time(store):
    pilot = FakePilot(hold=asyncio.Event())
    running = tasks(store, pilot)
    running.start("first", CLI)
    running.start("second", CLI)
    await asyncio.sleep(0)
    assert [goal for goal, _ in pilot.calls] == ["first"]
    pilot.hold.set()
    await background.idle()
    assert [goal for goal, _ in pilot.calls] == ["first", "second"]


async def test_the_phone_and_pc_each_run_a_task_at_once(store):
    phone, pc = FakePilot(hold=asyncio.Event()), FakePilot(hold=asyncio.Event())
    running = tasks(store, pilots={"phone": phone, "pc": pc})
    running.start("on the phone", CLI)
    running.start("on the pc", CLI, "pc")
    running.start("on the pc, next", CLI, "pc")
    await asyncio.sleep(0)
    assert [goal for goal, _ in phone.calls] == ["on the phone"]
    assert [goal for goal, _ in pc.calls] == ["on the pc"]
    assert pc.inbox == []  # it can be told things as it goes, like the phone's
    phone.hold.set()
    pc.hold.set()
    await background.idle()
    assert [goal for goal, _ in pc.calls] == ["on the pc", "on the pc, next"]


async def test_cancelling_stops_a_running_task(store):
    running = tasks(store, FakePilot(hold=asyncio.Event()))
    updates = _notified(running)
    running.start("forever", CLI)
    await asyncio.sleep(0)

    assert running.cancel(1) == "Task #1 cancelled."
    await background.idle()
    assert store.task(1).status == Status.CANCELLED
    assert updates == []
    assert running.cancel(1) == "Task #1 isn't running."


async def test_research_runs_beside_a_phone_task(store):
    pilot = FakePilot(hold=asyncio.Event())
    running = tasks(store, pilot)
    updates = _notified(running)
    running.start("Read the latest text", CLI)
    running.start("The best funds in 2026", CLI, "research")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    report = "Report: /reports/2\ntldr: The best funds in 2026: the gist."
    assert updates == [f"#2 done: {report}"]
    assert store.task(2).kind == "research"
    assert "<p>All about The best funds in 2026.</p>" in store.page(2)
    assert [s.text for s in store.steps(2)] == [
        "Researching.",
        "All about The best funds in 2026.",
        "Writing the report.",
        f"done: {report}",
    ]
    pilot.hold.set()
    await background.idle()


async def test_research_cant_be_told_anything_midway(store):
    running = tasks(store, researcher=FakeResearcher(hold=asyncio.Event()))
    running.start("The best funds in 2026", CLI, "research")
    await asyncio.sleep(0)
    assert running.answer(1, Answer("only UK ones")).startswith("Task #1 (research) can't be told")
    running.cancel(1)
    await background.idle()


async def test_without_a_report_the_research_is_passed_on_as_it_is(store):
    class Broken(FakeReporter):
        async def write(self, topic, material):
            raise RuntimeError("down")

    running = tasks(store, reporter=Broken())
    updates = _notified(running)
    running.start("The best funds in 2026", CLI, "research")
    await background.idle()
    assert updates == ["#1 done: All about The best funds in 2026."]
    assert store.page(1) is None


async def test_failed_research_is_a_failed_task(store):
    class Broken(FakeResearcher):
        async def research(self, question, deep=False):
            raise RuntimeError("OpenRouter is down")

    running = tasks(store, researcher=Broken())
    updates = _notified(running)
    running.start("The best funds in 2026", CLI, "research")
    await background.idle()
    assert updates == ["#1 failed: Research failed: OpenRouter is down"]


async def test_tasks_start_briefed_by_the_context_twin_but_research_doesnt(store):
    briefed = []

    async def brief(goal):
        briefed.append(goal)
        return "Cheapest ride; 5 stars; no tip."

    pilot = FakePilot()
    running = tasks(store, pilot, brief=brief)
    running.start("Uber home", CLI)
    running.start("Best funds in 2026", CLI, "research")
    await background.idle()
    assert "Uber home" in pilot.calls[0][0] and "Cheapest ride; 5 stars; no tip." in pilot.calls[0][0]
    assert "Briefing from the context twin:\nCheapest ride; 5 stars; no tip." in [s.text for s in store.steps(1)]

    running.answer(1, Answer("yes", approved=True))  # resumed: it was told at the start
    await background.idle()
    assert briefed == ["Uber home"]


async def test_a_code_task_picks_its_run_up_after_a_restart(store):
    """A deploy (often its own merge) restarts Archangel, but the GitHub run goes on: follow it, not report it lost."""
    following = store.add_task("Add a Telegram channel", CLI, "code")
    store.set_github_run(following.id, 41)
    unstarted = store.add_task("Add a Discord channel", CLI, "code")  # its run never found: nothing to follow
    phone = store.add_task("Post hello", CLI)
    interrupted = store.interrupt_running()

    coder = FakeCoder()
    running = tasks(store, coder=coder)
    updates = _notified(running)
    assert [t.id for t in running.pick_up(interrupted)] == [unstarted.id, phone.id]  # reported as before
    await background.idle()
    assert coder.changes == [("Add a Telegram channel", "archangel/task-1", 41)]
    assert updates == ["#1 done: https://github.com/pull/12 (tests pass)\nAdd a Telegram channel"]
    assert store.steps(following.id)[0].text == "Archangel restarted; following the same run again."
