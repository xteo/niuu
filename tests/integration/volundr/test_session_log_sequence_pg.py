"""``append_unless_taken`` on real PostgreSQL: one transaction, one writer per number."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio

from volundr.adapters.outbound.pg_session_event_log import PostgresSessionEventLog
from volundr.domain.models import SessionLogEntry
from volundr.domain.ports import TakenSeqs

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


def _entry(session_id: UUID, seq: int, text: str = "x", **overrides) -> SessionLogEntry:
    fields = {
        "session_id": session_id,
        "seq": seq,
        "kind": "terminal_frame",
        "payload": {"type": "terminal_frame", "text": text},
        "ts": datetime.now(UTC),
    }
    return SessionLogEntry(**{**fields, **overrides})


@pytest_asyncio.fixture(loop_scope="session")
async def session_id(db_pool: asyncpg.Pool) -> UUID:
    """A committed session: two writers need two connections, so no shared transaction."""
    sid = uuid4()
    await db_pool.execute(
        "INSERT INTO sessions (id, name, model) VALUES ($1, 'synthetic', 'm')", sid
    )
    yield sid
    await db_pool.execute("DELETE FROM session_event_log WHERE session_id = $1", sid)
    await db_pool.execute("DELETE FROM sessions WHERE id = $1", sid)


async def test_a_taken_number_stores_nothing_of_the_batch(db_pool, session_id) -> None:
    log = PostgresSessionEventLog(db_pool)
    other = _entry(session_id, 2, "other")
    await log.append([other])

    clash = await log.append_unless_taken(
        session_id, [_entry(session_id, seq, "mine") for seq in (1, 2, 3)]
    )

    assert clash == TakenSeqs(taken=[2], held=[])
    assert await log.read_after(session_id) == [other]


async def test_a_second_try_of_the_same_frames(db_pool, session_id) -> None:
    """Told by the producer's time and the kind: the content comes back scrubbed."""
    log = PostgresSessionEventLog(db_pool)
    first = _entry(session_id, 1, f"crash{chr(0)}dump{chr(0xD800)}", kind=f"odd{chr(0)}kind")
    assert await log.append_unless_taken(session_id, [first]) is None
    assert await log.append_unless_taken(session_id, [first, _entry(session_id, 2)]) is None
    assert [row.seq for row in await log.read_after(session_id)] == [1, 2]

    await log.append([_entry(session_id, 3, "other")])
    clash = await log.append_unless_taken(session_id, [first, _entry(session_id, 3)])
    assert clash == TakenSeqs(taken=[3], held=[1])


async def test_another_kind_at_the_same_time_is_another_frame(db_pool, session_id) -> None:
    log = PostgresSessionEventLog(db_pool)
    other = _entry(session_id, 1)
    await log.append([other])

    clash = await log.append_unless_taken(
        session_id, [_entry(session_id, 1, kind="assistant", ts=other.ts)]
    )

    assert clash == TakenSeqs(taken=[1], held=[])
    assert await log.read_after(session_id) == [other]


async def test_usage_is_counted_once(db_pool, session_id) -> None:
    log = PostgresSessionEventLog(db_pool)
    payload = {
        "type": "result",
        "usage": {"input_tokens": 100, "output_tokens": 10},
        "modelUsage": {"synthetic": {"inputTokens": 100, "outputTokens": 10}},
    }
    result = _entry(session_id, 1, kind="result", payload=payload)
    read = "SELECT session_usage::text FROM sessions WHERE id = $1"
    await log.append_unless_taken(session_id, [result])
    once = await db_pool.fetchval(read, session_id)
    await log.append_unless_taken(session_id, [result])

    assert await db_pool.fetchval(read, session_id) == once


async def test_two_writers_never_share_a_number(db_pool, session_id) -> None:
    """Each batch lands whole or not at all, and whoever is refused moves above."""
    log = PostgresSessionEventLog(db_pool)

    async def writer(name: str, batches: int = 25, size: int = 4) -> int:
        refused, seq = 0, 1
        for batch in range(batches):
            while True:
                entries = [
                    _entry(session_id, seq + n, f"{name}-{batch * size + n}") for n in range(size)
                ]
                if await log.append_unless_taken(session_id, entries) is None:
                    break
                refused += 1
                seq = await log.latest_seq(session_id) + 1
            seq += size
        return refused

    refused = await asyncio.gather(*(writer(name) for name in "abc"))

    texts = [row.payload["text"] for row in await log.read_after(session_id)]
    assert len(texts) == 300 and sum(refused) > 0
    for name in "abc":
        assert [t for t in texts if t.startswith(name)] == [f"{name}-{n}" for n in range(100)]
