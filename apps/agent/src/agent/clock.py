"""The date, for the agents that aren't otherwise told the time (the orchestrator is told the hour)."""

from datetime import date


def today() -> str:
    """An instruction, read each run: "Today is Sunday 20 December 2026."."""
    return f"Today is {date.today():%A %d %B %Y}."
