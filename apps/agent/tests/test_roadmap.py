import pytest
from fakes import panel, request

from agent import roadmap
from agent.roadmap import Item, parse

DOC = """# Roadmap

| # | Milestone | You can… | Proves |
|---|---|---|---|
| M1 ✅ | Chat | talk | a brain |
| M2 | Files | hand it a PDF | a folder |
| M2a ✅ | Sub step | one | two |
| Later | Telegram | message it | another channel |

## M2 requirements (files) (from the owner)

Prose is not an item.

- **Stores** what it's given.
- Reads it.

**Plan (sketch)**
- Use `tools`.

## Cleanup (done)

- Belongs to no milestone.

## M1 (done)

- Shipped.
"""


def test_milestones_come_with_status_and_items():
    result = parse(DOC)
    assert [(m.id, m.status, m.name) for m in result.milestones] == [
        ("M1", "done", "Chat"),
        ("M2", "open", "Files"),
        ("M2a", "done", "Sub step"),
        ("Later", "later", "Telegram"),
    ]
    one, two = result.milestones[:2]
    assert (two.can, two.proves) == ("hand it a PDF", "a folder")
    assert one.items == [Item("Shipped.")]
    assert two.items == [
        Item("**Stores** what it's given."),
        Item("Reads it."),
        Item("Use `tools`.", "Plan (sketch)"),
    ]


def test_a_section_for_an_unlisted_milestone_is_ignored():
    result = parse(DOC.replace("| M2 | Files | hand it a PDF | a folder |\n", ""))
    assert [m.id for m in result.milestones] == ["M1", "M2a", "Later"]
    assert all(not m.items or m.id == "M1" for m in result.milestones)


def test_a_short_row_keeps_what_it_has():
    result = parse("| # | Milestone |\n|---|---|\n| M7 ✅ | Deploy |\n")
    assert [(m.id, m.name, m.can, m.proves) for m in result.milestones] == [("M7", "Deploy", "", "")]


# No milestone, no name, listed twice.
@pytest.mark.parametrize("row", ["| not a milestone | x | y | z |", "| M3 |", "| M1 | Again | | |"])
def test_a_row_that_doesn_t_fit_raises(row):
    with pytest.raises(ValueError, match="Line 7"):
        parse(DOC.replace("| M2a ✅ | Sub step | one | two |", row))


@pytest.mark.parametrize("text", ["", "no table here", "| a |\n|---|", "## M1\n- orphan"])
def test_no_milestones_raises(text):
    with pytest.raises(ValueError):
        parse(text)


def test_the_real_roadmap_parses_cleanly():
    result = roadmap.read()  # raises on anything that doesn't fit
    assert len(result.milestones) > 20
    assert {m.status for m in result.milestones} == {"done", "open", "later"}
    assert all(m.name for m in result.milestones)
    assert any(m.items for m in result.milestones)


async def test_the_panel_serves_the_document_parsed(store, monkeypatch, tmp_path):
    doc = tmp_path / "roadmap.md"
    doc.write_text(DOC)
    monkeypatch.setattr(roadmap, "DOCUMENT", doc)
    served = (await request(panel(store), "GET", "/api/roadmap")).json()
    assert [m["id"] for m in served["milestones"]] == ["M1", "M2", "M2a", "Later"]
    assert served["milestones"][1]["items"][2] == {"text": "Use `tools`.", "group": "Plan (sketch)"}
