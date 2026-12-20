import httpx
import pytest
from fakes import SCREEN

from agent.devices.vision import Box, FallbackVision
from agent.messages import Image

BOX = Box(0.1, 0.1, 0.2, 0.2)


class FakeVision:
    def __init__(self, answer: Box | None | Exception):
        self.answer = answer
        self.asked = 0

    async def find(self, screen: Image, target: str) -> Box | None:
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def find(primary: FakeVision, fallback: FakeVision) -> Box | None:
    return await FallbackVision(primary, fallback).find(SCREEN, "the Send button")


async def test_the_fallback_is_not_asked_when_the_primary_finds_it():
    fallback = FakeVision(None)
    assert await find(FakeVision(BOX), fallback) == BOX
    assert fallback.asked == 0


@pytest.mark.parametrize("primary", [None, httpx.ConnectError("down")], ids=["misses", "fails"])
async def test_the_fallback_looks_when_the_primary_misses_or_fails(primary):
    assert await find(FakeVision(primary), FakeVision(BOX)) == BOX
