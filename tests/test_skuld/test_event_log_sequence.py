"""One number per frame: the real broker against the real log route.

Forge marks a clash with a ``log_conflict`` row at ``highest number + 1``, which is the
number the broker gives its next frame. Every frame here goes through both, over an
in-memory log, so a frame that lost its number is missing from what the log stored.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from niuu.domain.notifications import NotificationDraft
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.forge_mcp.host import BrokerForgeMcpHost
from tests.test_adapters.test_rest_session_log import InMemoryLog, allow_log_access
from volundr.adapters.inbound.rest_session_log import SequenceConflicts, create_session_log_router
from volundr.domain.models import SessionLogEntry

SESSION_ID = uuid.uuid4()
FORGE = "http://forge.test"
KIND = "terminal_frame"


class Forge:
    """The real log route over an in-memory log, with faults between it and the broker."""

    def __init__(self, *, knows_renumbers: bool = True) -> None:
        self.log = InMemoryLog()
        self.conflicts = SequenceConflicts()
        self.knows_renumbers = knows_renumbers
        self.lose_answers = 0
        self.unreachable = False
        self.odd_answer: dict[str, Any] | None = None
        self.delay_next = False
        self.delayed: list[httpx.Request] = []
        self.posts: list[dict[str, Any]] = []
        self.before_answer: Any = None
        self._app = self._start()

    def _start(self) -> FastAPI:
        app = FastAPI()
        app.include_router(
            create_session_log_router(
                self.log,
                session_service=allow_log_access(app),
                sequence_conflicts=self.conflicts,
            )
        )
        return app

    def restart(self) -> None:
        self._app = self._start()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if self.unreachable:
            raise httpx.ConnectError("refused", request=request)
        if self.odd_answer is not None:
            return httpx.Response(201, json=self.odd_answer)
        if self.delay_next:
            self.delay_next = False
            self.delayed.append(request)
            raise httpx.ReadTimeout("still on its way", request=request)
        content = request.content
        if request.method == "POST":
            body = json.loads(content)
            self.posts.append(body)
            if not self.knows_renumbers:
                body = {"entries": body["entries"]}
            content = json.dumps(body).encode()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._app), base_url=FORGE
        ) as client:
            answer = await client.request(
                request.method,
                request.url.raw_path.decode(),
                content=content,
                headers={"content-type": "application/json"},
            )
        if self.before_answer is not None:
            self.before_answer()
        if self.lose_answers:
            self.lose_answers -= 1
            raise httpx.ReadTimeout("the answer is lost", request=request)
        return httpx.Response(answer.status_code, content=answer.content)

    async def rows(self) -> list[SessionLogEntry]:
        return await self.log.read_after(SESSION_ID)

    async def numbers(self) -> list[int]:
        """The ``n`` of every stored test frame, in log order."""
        return [row.payload["n"] for row in await self.rows() if row.kind == KIND]

    async def foreign(self, *seqs: int) -> None:
        """Rows of another writer."""
        await self.log.append(
            [
                SessionLogEntry(
                    session_id=SESSION_ID,
                    seq=seq,
                    kind="assistant",
                    payload={"type": "assistant", "foreign": seq},
                    ts=datetime.now(UTC),
                )
                for seq in seqs
            ]
        )


class OldBroker(Broker):
    """Sends what brokers before this field sent; it never moves a frame."""

    async def _post_event_log_batch(self) -> bool:
        batch = self._event_log_buffer[: self._settings.event_log_batch_size]
        if not batch:
            return False
        client = await self._get_http_client()
        path = self.FORGE_LOG_PATH_TEMPLATE.format(sid=self.session_id)
        await client.post(path, json={"entries": batch})
        del self._event_log_buffer[: len(batch)]
        return False


def make_broker(tmp_path, forge: Forge, cls: type[Broker] = Broker, **settings: Any) -> Broker:
    broker = cls(
        settings=SkuldSettings(
            session={"id": str(SESSION_ID), "workspace_dir": str(tmp_path / "ws")},
            volundr_api_url=FORGE,
            external_api_token="synthetic",
            **settings,
        )
    )
    broker._save_conversation_history = lambda: None  # type: ignore[method-assign]
    headers = broker._build_auth_headers()
    broker._http_client = httpx.AsyncClient(
        base_url=FORGE, transport=httpx.MockTransport(forge.handle), headers=headers
    )
    broker._http_client_jwt = broker._user_jwt
    broker._http_client_auth_header = headers.get("Authorization", "")
    broker._event_log_head_known = True
    return broker


def emit(broker: Broker, *numbers: int) -> None:
    for n in numbers:
        broker._enqueue_event_log({"type": KIND, "n": n})


async def _batches(broker: Broker, count: int, size: int = 3, start: int = 0) -> list[int]:
    for batch in range(count):
        emit(broker, *range(start + batch * size, start + (batch + 1) * size))
        await broker._flush_event_log()
    return list(range(start, start + count * size))


class TestEveryFrameKeepsItsPlace:
    async def test_a_clash_costs_no_frame_and_leaves_no_marker(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1)

        assert await _batches(broker, 5) == await forge.numbers()

        rows = await forge.rows()
        assert [row.seq for row in rows] == list(range(1, 17))
        assert rows[0].payload == {"type": "assistant", "foreign": 1}
        assert {row.kind for row in rows[1:]} == {KIND}
        assert forge.conflicts.health() == {"total": 1, "sessions": {str(SESSION_ID)[:8]: 1}}

    async def test_a_clash_in_the_middle_keeps_the_order(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(3, 4)
        emit(broker, *range(6))
        await broker._flush_event_log()

        assert await forge.numbers() == list(range(6))
        assert broker._event_log_seq == (await forge.rows())[-1].seq

    async def test_frames_that_arrive_during_a_refused_post(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1, 2, 3, 4)
        late = iter(range(3, 100))
        forge.before_answer = lambda: emit(broker, next(late))
        emit(broker, 0, 1, 2)
        await broker._flush_event_log()
        forge.before_answer = None
        await broker._flush_event_log()

        numbers = await forge.numbers()
        assert numbers == list(range(len(numbers))) and len(numbers) >= 4
        assert broker._event_log_buffer == []

    async def test_frames_hooks_and_turns_at_the_same_moment(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_batch_size=7)
        await forge.foreign(2, 5)
        done = asyncio.Event()

        async def producer(first: int) -> None:
            for n in range(first, first + 40):
                emit(broker, n)
                await asyncio.sleep(0)

        async def flusher() -> None:
            while not done.is_set() or broker._event_log_buffer:
                await broker._flush_event_log()
                await asyncio.sleep(0)

        async def intruder() -> None:
            for _ in range(10):
                await asyncio.sleep(0.002)
                await forge.foreign(await forge.log.latest_seq(SESSION_ID) + 1)

        async def producers() -> None:
            await asyncio.gather(*(producer(first) for first in (0, 100, 200)), intruder())
            done.set()

        await asyncio.gather(producers(), flusher())

        stored = await forge.numbers()
        expected = [n for first in (0, 100, 200) for n in range(first, first + 40)]
        assert sorted(stored) == expected
        for first in (0, 100, 200):
            own = [n for n in stored if first <= n < first + 40]
            assert own == sorted(own)

    async def test_the_open_turn_follows_its_frame(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1, 2)
        emit(broker, 0, 1)
        broker._pending_assistant_last_seq = broker._event_log_seq
        await broker._flush_event_log()

        assert broker._pending_assistant_last_seq == (await forge.rows())[-1].seq == 4

    async def test_free_numbers_below_the_head_move_too(self, tmp_path) -> None:
        """A reader that has seen the highest number gets every frame stored after it."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        broker._event_log_seq = 5
        emit(broker, 0, 1, 2)
        await forge.foreign(8)
        await broker._flush_event_log()

        after = await forge.log.read_after(SESSION_ID, after_seq=8)
        assert [(row.seq, row.payload["n"]) for row in after] == [(9, 0), (10, 1), (11, 2)]

    async def test_free_numbers_move_after_a_second_refusal_too(self, tmp_path) -> None:
        """The first refusal is an answer: it leaves no post behind that could still land."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1)
        post, races = broker._http_client.post, iter([None, 5])

        async def raced(*args: Any, **kwargs: Any) -> httpx.Response:
            if (seq := next(races, None)) is not None:
                await forge.foreign(seq)
            return await post(*args, **kwargs)

        broker._http_client.post = raced  # type: ignore[method-assign]
        emit(broker, *range(10))
        await broker._flush_event_log()

        rows = await forge.rows()
        assert await forge.numbers() == list(range(10))
        assert [row.seq for row in rows] == [1, 5, *range(6, 16)]

    @pytest.mark.parametrize(
        "taken",
        [{}, {"taken": None}, {"taken": []}, {"taken": ["1", True, None]}, {"taken": [99]}],
    )
    async def test_a_refusal_without_a_usable_number(self, tmp_path, taken) -> None:
        """It is no answer: nothing is settled, moved or dropped, and the next one counts."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        emit(broker, 0, 1)
        receipt = broker._watch_event_log_entry(broker._event_log_buffer[0])
        forge.odd_answer = {"stored": False, "latest_seq": 12, "held": [1], **taken}
        assert await broker._flush_event_log() is False

        assert [entry["seq"] for entry in broker._event_log_buffer] == [1, 2]
        assert broker._event_log_seq == 2
        assert not receipt.done()

        forge.odd_answer = None
        await broker._flush_event_log()
        assert await forge.numbers() == [0, 1]
        assert receipt.result() is True


class TestRestarts:
    async def test_the_last_flush_of_the_broker_before(self, tmp_path) -> None:
        forge = Forge()
        before = make_broker(tmp_path, forge)
        emit(before, 0, 1, 2)
        after = make_broker(tmp_path, forge)  # read the head (0) before that flush
        await before._flush_event_log()
        emit(after, 10, 11, 12)
        await after._flush_event_log()
        emit(before, 3)
        await before._flush_event_log()
        emit(after, 13)
        await after._flush_event_log()

        assert await forge.numbers() == [0, 1, 2, 10, 11, 12, 3, 13]

    async def test_an_answer_lost_with_forge_stores_nothing_twice(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        forge.lose_answers = 1
        emit(broker, 0, 1)
        await broker._flush_event_log()
        forge.restart()
        emit(broker, 2)
        await broker._flush_event_log()

        assert await forge.numbers() == [0, 1, 2]
        assert forge.conflicts.health()["total"] == 0

    async def test_an_answer_lost_and_then_a_clash(self, tmp_path) -> None:
        """What an earlier try stored is held, not sent again under a new number."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        forge.lose_answers = 1
        emit(broker, 0, 1)
        held = broker._watch_event_log_entry(broker._event_log_buffer[0])
        await broker._flush_event_log()
        await forge.foreign(3)
        emit(broker, 2, 3)
        await broker._flush_event_log()

        assert await forge.numbers() == [0, 1, 2, 3]
        assert [row.seq for row in await forge.rows()] == [1, 2, 3, 4, 5]
        assert held.result() is True

    async def test_a_post_that_lands_after_the_clash(self, tmp_path) -> None:
        """Its frames keep their free numbers: moved, they would be stored a second time."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        forge.delay_next = True
        emit(broker, 0, 1)
        await broker._flush_event_log()
        await forge.foreign(4)
        emit(broker, 2, 3)
        await broker._flush_event_log()
        [late] = forge.delayed
        await forge.handle(late)

        assert await forge.numbers() == [0, 1, 2, 3]
        assert [row.seq for row in await forge.rows()] == [1, 2, 4, 5, 6]

    async def test_an_answer_lost_after_renumbering(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1)

        def lose_the_next() -> None:
            forge.lose_answers = 1 if len(forge.posts) == 2 else 0

        forge.before_answer = lose_the_next
        emit(broker, 0, 1)
        await broker._flush_event_log()
        assert len(broker._event_log_buffer) == 2
        await broker._flush_event_log()

        assert await forge.numbers() == [0, 1]

    async def test_a_clash_while_the_broker_stops(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_batch_size=2)
        await forge.foreign(1, 2, 3)
        emit(broker, *range(5))
        await broker._stop_event_log()

        assert await forge.numbers() == list(range(5))

    async def test_a_writer_that_is_always_first_while_the_broker_stops(self, tmp_path) -> None:
        """Three refusals in a row are not an unreachable Forge."""
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        post, races = broker._http_client.post, iter(range(5))

        async def beaten(*args: Any, **kwargs: Any) -> httpx.Response:
            if next(races, None) is not None:
                await forge.foreign(await forge.log.latest_seq(SESSION_ID) + 1)
            return await post(*args, **kwargs)

        broker._http_client.post = beaten  # type: ignore[method-assign]
        emit(broker, 0, 1)
        await broker._stop_event_log()

        assert await forge.numbers() == [0, 1]

    async def test_a_writer_that_never_stops_does_not_hold_the_stop(self, tmp_path, caplog) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        post = broker._http_client.post

        async def beaten(*args: Any, **kwargs: Any) -> httpx.Response:
            await forge.foreign(await forge.log.latest_seq(SESSION_ID) + 1)
            return await post(*args, **kwargs)

        broker._http_client.post = beaten  # type: ignore[method-assign]
        emit(broker, 0, 1)
        await broker._stop_event_log()

        assert len(forge.posts) == broker.EVENT_LOG_RENUMBER_ATTEMPTS**2
        assert "did not confirm 2 frames" in caplog.text

    async def test_an_unreachable_forge_at_the_stop_is_reported(self, tmp_path, caplog) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)
        forge.unreachable = True
        emit(broker, 0, 1)
        await broker._stop_event_log()

        assert await forge.numbers() == []
        assert "did not confirm 2 frames" in caplog.text

    async def test_a_frame_that_arrives_during_the_last_post(self, tmp_path, caplog) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge)

        def one_more() -> None:
            forge.before_answer = None
            emit(broker, 1)

        forge.before_answer = one_more
        emit(broker, 0)
        await broker._stop_event_log()

        assert await forge.numbers() == [0, 1]
        assert "did not confirm" not in caplog.text


class TestOverflow:
    @pytest.mark.parametrize("foreign", [(1, 2), (3,)])
    async def test_overflow_while_a_batch_is_refused(self, tmp_path, foreign) -> None:
        """The gap marker moves with its range and never covers a frame still to come.

        Also when only the last number of its range is taken.
        """
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_max_buffer=4)
        await forge.foreign(*foreign)
        emit(broker, 0, 1, 2)

        def flood() -> None:
            forge.before_answer = None
            emit(broker, 3, 4, 5, 6)

        forge.before_answer = flood
        await broker._flush_event_log()
        emit(broker, 7)
        await broker._flush_event_log()

        rows = await forge.rows()
        [gap] = [row for row in rows if row.kind == "log_gap"]
        assert await forge.numbers() == [3, 4, 5, 6, 7]
        assert gap.payload["dropped"] == 3
        assert gap.payload["first_seq"] == gap.seq
        assert gap.payload["last_seq"] == gap.seq + 2
        assert gap.payload["last_seq"] < min(row.seq for row in rows if row.kind == KIND)
        assert broker._event_log_buffer == []

    async def test_a_gap_over_a_frame_that_is_stored(self, tmp_path) -> None:
        """An answer is lost, then the buffer runs over: what is held stays stored once."""
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_max_buffer=2)
        forge.lose_answers = 1
        emit(broker, 0, 1)
        await broker._flush_event_log()
        emit(broker, 2)
        await broker._flush_event_log()

        assert await forge.numbers() == [0, 1, 2]
        assert broker._event_log_buffer == []

    async def test_a_held_gap_that_grows_during_the_post(self, tmp_path) -> None:
        """Volundr holds the marker for 1 to 5: the wider one counts only the new losses."""
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_max_buffer=2, event_log_batch_size=1)
        forge.lose_answers = 1
        emit(broker, *range(7))
        await broker._flush_event_log()
        await forge.foreign(6)
        broker._settings.event_log_batch_size = 10

        def flood() -> None:
            forge.before_answer = None
            emit(broker, 7, 8, 9)

        forge.before_answer = flood
        await broker._flush_event_log()

        rows = await forge.rows()
        gaps = [row.payload for row in rows if row.kind == "log_gap"]
        assert await forge.numbers() == [8, 9]
        assert [gap["dropped"] for gap in gaps] == [5, 3]
        assert [(gap["first_seq"], gap["last_seq"]) for gap in gaps] == [(1, 5), (7, 9)]
        assert [row.seq for row in rows] == [1, 6, 7, 10, 11]

    async def test_a_gap_over_nothing_but_held_frames(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_max_buffer=3)
        forge.lose_answers = 1
        emit(broker, 0, 1)
        await broker._flush_event_log()
        await forge.foreign(3)
        emit(broker, 2)

        def one_more() -> None:
            forge.before_answer = None
            emit(broker, 3)

        forge.before_answer = one_more
        await broker._flush_event_log()

        assert await forge.numbers() == [0, 1, 2, 3]
        assert "log_gap" not in {row.kind for row in await forge.rows()}

    async def test_a_gap_whose_number_is_taken(self, tmp_path) -> None:
        forge = Forge()
        broker = make_broker(tmp_path, forge, event_log_max_buffer=3, event_log_batch_size=1)
        await forge.foreign(1)
        emit(broker, *range(10))
        for _ in range(6):
            await broker._flush_event_log()

        assert await forge.numbers() == [7, 8, 9]
        assert [row.kind for row in await forge.rows()].count("log_gap") == 1
        assert broker._event_log_buffer == []


DRAFT = NotificationDraft(kind="milestone", severity="info", title="Synthetic")


class TestNotify:
    @pytest.fixture
    async def session(self, tmp_path):
        forge = Forge()
        broker = make_broker(
            tmp_path,
            forge,
            event_log_flush_interval_ms=5,
            forge_mcp={"runtime_dir": str(tmp_path / "rt"), "notify_confirm_timeout_s": 2.0},
        )
        broker.sent = []  # type: ignore[attr-defined]

        async def broadcast(frame: dict) -> None:
            broker.sent.append(frame)  # type: ignore[attr-defined]

        broker._channels.broadcast = broadcast  # type: ignore[method-assign]
        broker._event_log_task = asyncio.create_task(broker._event_log_flush_loop())
        yield forge, broker, BrokerForgeMcpHost(broker, client=None)  # type: ignore[arg-type]
        await broker._stop_event_log()

    @staticmethod
    async def _turns(forge: Forge) -> list[SessionLogEntry]:
        return [row for row in await forge.rows() if row.kind == "conversation.turn"]

    @pytest.mark.parametrize("key", [None, "nightly"])
    async def test_a_taken_number_is_one_success(self, session, key) -> None:
        forge, broker, host = session
        await forge.foreign(1, 2)

        result = await host.notify(DRAFT, idempotency_key=key)

        [turn] = await self._turns(forge)
        assert result["state"] == "committed"
        assert result["session_seq"] == turn.seq == 3
        assert turn.payload["turn"]["id"] == result["turn_id"]
        assert len(broker.sent) == len(broker._conversation_turns) == 1

    async def test_the_same_key_again_is_a_duplicate(self, session) -> None:
        forge, broker, host = session
        await forge.foreign(1)
        first = await host.notify(DRAFT, idempotency_key="nightly")
        again = await host.notify(DRAFT, idempotency_key="nightly")

        assert again == {**first, "state": "duplicate"}
        assert len(await self._turns(forge)) == len(broker.sent) == 1

    async def test_a_pending_send_reports_the_number_it_got(self, session) -> None:
        forge, broker, host = session
        broker._settings.forge_mcp.notify_confirm_timeout_s = 0.01
        await broker._event_log_lock.acquire()  # Forge is slow
        pending = await host.notify(DRAFT, idempotency_key="nightly")
        await forge.foreign(1, 2, 3)
        broker._event_log_lock.release()
        broker._settings.forge_mcp.notify_confirm_timeout_s = 2.0
        settled = await host.notify(DRAFT, idempotency_key="nightly")

        [turn] = await self._turns(forge)
        assert pending["state"] == "pending" and settled["state"] == "duplicate"
        assert settled["session_seq"] == turn.seq == 4


class TestMixedAges:
    async def test_an_older_forge_costs_one_frame_once(self, tmp_path) -> None:
        """It drops the clashing frame and marks it, as before; the chain does not start."""
        forge = Forge(knows_renumbers=False)
        broker = make_broker(tmp_path, forge)
        await forge.foreign(1)
        receipt = broker._watch_event_log_entry(
            broker._enqueue_event_log({"type": KIND, "n": -1})  # type: ignore[arg-type]
        )
        expected = await _batches(broker, 4)

        assert await forge.numbers() == expected
        assert receipt.result() is False
        assert [row.kind for row in await forge.rows()].count("log_conflict") == 1

    async def test_an_older_broker_loses_two_frames_not_one_of_every_batch(self, tmp_path) -> None:
        """One to the other writer, one to the marker; then the chain ends."""
        forge = Forge()
        broker = make_broker(tmp_path, forge, OldBroker)
        await forge.foreign(1)
        await _batches(broker, 5)

        assert await forge.numbers() == [1, 2, *range(4, 15)]
        assert [row.kind for row in await forge.rows()].count("log_conflict") == 1
        assert forge.conflicts.health()["total"] == 2

    async def test_a_batch_that_cannot_be_told_apart_takes_the_older_way(self) -> None:
        """Without its time a retry looks like another frame, and two frames under one
        number inside a batch would hide each other: neither may be answered as stored."""
        forge = Forge()
        entry = {"seq": 1, "kind": KIND, "payload": {"n": 1}}
        timed = {"seq": 5, "kind": KIND, "payload": {"n": 5}, "ts": "2026-01-01T00:00:00Z"}
        for entries in ([entry], [entry], [timed, {**timed, "payload": {"n": 6}}]):
            request = httpx.Request(
                "POST",
                f"{FORGE}/api/v1/forge/sessions/{SESSION_ID}/log",
                json={"entries": entries, "renumbers": True},
            )
            answer = (await forge.handle(request)).json()
            assert "stored" not in answer
        assert answer["conflicts"] == [5]
