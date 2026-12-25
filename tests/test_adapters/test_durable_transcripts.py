"""Durable transcript rebuilds: single flight per session, shallow results cached per seq."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from volundr.adapters.inbound.durable_transcripts import DurableTranscripts


def _transcript(text: str = "x" * 50_000) -> dict:
    return {
        "turns": [
            {"id": "t1", "role": "user", "content": "hi", "parts": []},
            {
                "id": "t2",
                "role": "assistant",
                "parts": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}},
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": text},
                ],
            },
        ]
    }


class FakeSource:
    """Counts rebuilds; each one can be held open to test overlap."""

    def __init__(self, seq: int = 7) -> None:
        self.seq = seq
        self.rebuilds = 0
        self.running = 0
        self.max_running = 0
        self.gate: asyncio.Event | None = None

    async def durable_latest_seq(self, session_id: UUID) -> int:
        return self.seq

    async def get_transcript(self, session_id: UUID) -> dict:
        self.rebuilds += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            if self.gate is not None:
                await self.gate.wait()
            return _transcript()
        finally:
            self.running -= 1


async def test_shallow_is_elided_and_rebuilt_once_per_seq():
    source, cache, sid = FakeSource(), DurableTranscripts(), uuid4()

    first = await cache.shallow(source, sid)
    again = await cache.shallow(source, sid)

    assert source.rebuilds == 1
    assert again is first
    result = first["turns"][1]["parts"][1]
    assert "x" * 50_000 not in str(result), "the cached copy must be the elided one"


async def test_a_new_event_rebuilds():
    source, cache, sid = FakeSource(), DurableTranscripts(), uuid4()
    await cache.shallow(source, sid)

    source.seq = 8
    await cache.shallow(source, sid)

    assert source.rebuilds == 2


async def test_no_event_log_is_never_cached():
    source, cache, sid = FakeSource(seq=0), DurableTranscripts(), uuid4()

    await cache.shallow(source, sid)
    await cache.shallow(source, sid)

    assert source.rebuilds == 2


async def test_concurrent_shallow_reads_share_one_rebuild():
    source, cache, sid = FakeSource(), DurableTranscripts(), uuid4()
    source.gate = asyncio.Event()

    reads = [asyncio.create_task(cache.shallow(source, sid)) for _ in range(4)]
    await asyncio.sleep(0)
    source.gate.set()
    results = await asyncio.gather(*reads)

    assert source.rebuilds == 1
    assert all(r is results[0] for r in results)


async def test_full_reads_never_overlap_and_are_not_cached():
    source, cache, sid = FakeSource(), DurableTranscripts(), uuid4()
    source.gate = asyncio.Event()

    reads = [asyncio.create_task(cache.full(source, sid)) for _ in range(3)]
    await asyncio.sleep(0)
    source.gate.set()
    results = await asyncio.gather(*reads)

    assert source.rebuilds == 3
    assert source.max_running == 1
    assert "x" * 50_000 in str(results[0]), "full reads keep the tool_result content"


async def test_different_sessions_rebuild_in_parallel():
    source, cache = FakeSource(), DurableTranscripts()
    source.gate = asyncio.Event()

    reads = [asyncio.create_task(cache.full(source, uuid4())) for _ in range(2)]
    await asyncio.sleep(0)
    source.gate.set()
    await asyncio.gather(*reads)

    assert source.max_running == 2


async def test_least_recently_used_sessions_are_dropped():
    source, cache = FakeSource(), DurableTranscripts(max_sessions=2)
    a, b, c = uuid4(), uuid4(), uuid4()

    await cache.shallow(source, a)
    await cache.shallow(source, b)
    await cache.shallow(source, a)  # a is now the most recent
    await cache.shallow(source, c)  # drops b
    rebuilds = source.rebuilds
    await cache.shallow(source, a)
    await cache.shallow(source, b)

    assert source.rebuilds == rebuilds + 1


# --- one message in full from the kept shallow transcript (LEX-3940) ---


class LogSource(FakeSource):
    """A source whose tool bodies can be read from the log, or not."""

    def __init__(self, seq: int = 7) -> None:
        super().__init__(seq)
        self.asked: list = []
        self.bodies: dict = {("tool_result", "toolu_1"): "x" * 50_000}

    async def get_tool_bodies(self, session_id: UUID, refs: list) -> dict:
        self.asked.append(refs)
        return {ref: self.bodies[ref] for ref in refs if ref in self.bodies}


async def test_one_message_comes_in_full_without_a_rebuild():
    source, cache, sid = LogSource(), DurableTranscripts(), uuid4()
    await cache.shallow(source, sid)

    heavy = await cache.item(source, sid, "t2", shallow=False)
    light = await cache.item(source, sid, "t1", shallow=False)

    assert json.dumps(heavy.turn) == json.dumps(_transcript()["turns"][1])
    assert light.turn == _transcript()["turns"][0]
    assert source.rebuilds == 1
    assert source.asked == [[("tool_result", "toolu_1")]], "only the elided body is read"
    assert [row["id"] for row in heavy.listing] == ["t1", "t2"]


async def test_a_cold_message_read_rebuilds_once_and_warms_the_listing():
    source, cache, sid = LogSource(), DurableTranscripts(), uuid4()

    item = await cache.item(source, sid, "t2", shallow=False)
    await cache.shallow(source, sid)
    await cache.item(source, sid, "t2", shallow=True)

    assert item.turn == _transcript()["turns"][1]
    assert (source.rebuilds, source.asked) == (1, [])


@pytest.mark.parametrize("found", [None, "x" * 49_999 + "y", ["x" * 50_000]])
async def test_a_body_that_is_not_proven_the_same_is_rebuilt(found):
    """Same size and same first characters are not enough."""
    source, cache, sid = LogSource(), DurableTranscripts(), uuid4()
    source.bodies = {} if found is None else {("tool_result", "toolu_1"): found}
    await cache.shallow(source, sid)

    item = await cache.item(source, sid, "t2", shallow=False)

    assert item.turn == _transcript()["turns"][1]
    assert source.rebuilds == 2


async def test_a_message_after_the_log_grew_is_read_from_the_new_log():
    source, cache, sid = LogSource(), DurableTranscripts(), uuid4()
    await cache.shallow(source, sid)
    source.seq = 8

    await cache.item(source, sid, "t2", shallow=False)

    assert source.rebuilds == 2 and source.asked == []


async def test_an_unknown_message_is_looked_for_in_a_new_rebuild():
    """An archive written after the listing was kept can hold it, at the same log seq."""
    source, cache, sid = LogSource(), DurableTranscripts(), uuid4()
    await cache.shallow(source, sid)
    assert (await cache.item(source, sid, "nowhere", shallow=False)).turn is None
    archived = {"turns": [*_transcript()["turns"], {"id": "t3", "role": "user", "content": "x"}]}
    source.get_transcript = AsyncMock(return_value=archived)

    found = await cache.item(source, sid, "t3", shallow=False)

    assert found.turn == archived["turns"][-1]
    assert [row["id"] for row in found.listing] == ["t1", "t2", "t3"]
    assert (await cache.item(source, sid, "t3", shallow=False)).turn == found.turn
    source.get_transcript.assert_awaited_once()
