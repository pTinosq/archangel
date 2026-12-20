"""Work set going and not waited for. asyncio holds tasks only weakly, so one could be dropped mid-way: each is held
here until it's done."""

import asyncio
from collections.abc import Coroutine
from contextvars import Context

_everyone: set[asyncio.Task] = set()


class Background:
    """One owner's work (the gateway's, the twin's…), so it can wait for its own."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()

    def start(self, work: Coroutine, context: Context | None = None) -> asyncio.Task:
        task = asyncio.create_task(work, context=context)
        for held in self._tasks, _everyone:
            held.add(task)
            task.add_done_callback(held.discard)
        return task

    async def idle(self) -> None:
        """Until all of it, and whatever it sets going, is done."""
        await _settled(self._tasks)


async def idle() -> None:
    """Until everything set going in the background is done: what tests wait for before they look."""
    await _settled(_everyone)


async def _settled(tasks: set[asyncio.Task]) -> None:
    while tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
