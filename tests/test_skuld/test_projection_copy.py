"""LEX-3940: the broker's kept conversation rows are never older than the conversation."""

from __future__ import annotations

import asyncio
import gc
import logging
import tracemalloc
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from skuld.conversation_models import ConversationTurn
from skuld.conversation_read import ProjectionCopy, _build
from skuld.forge_mcp.host import BrokerForgeMcpHost
from tests.support.conversation_reads import (
    START,
    agent,
    answer,
    call,
    every_kind_of_row,
    make_broker,
    many_rows,
    open_reads,
    stamp,
    text,
    user,
    write_open_turn,
)
from volundr.adapters.inbound.conversation_copies import ConversationCopySlots

KEEP = 60.0


def _broker(tmp_path, turns=None, *, min_turns=0, max_bytes=32 * 1024 * 1024, max_seconds=900.0):
    broker = make_broker(tmp_path, every_kind_of_row() if turns is None else turns)
    broker._projection_copy = ProjectionCopy(
        min_turns=min_turns, max_bytes=max_bytes, max_seconds=max_seconds
    )
    return broker


def _row(broker, turn_id):
    return next(turn for turn in broker._conversation_turns if turn.id == turn_id)


# --- every way a conversation changes ---


async def _new_message(broker):
    broker._append_turn(ConversationTurn(**user("u-new", "one more", 70)))


async def _new_hidden_row(broker):
    hidden = agent("a-hidden", "between agents", [text("x")], visibility="internal")
    broker._append_turn(ConversationTurn(**hidden))


async def _finished_turn(broker):
    write_open_turn(broker)
    broker._flush_pending_assistant_turn(metadata={"status": "completed"})


async def _question_closed(broker):
    frame = {
        "type": "ask_user_resolved",
        "control_kind": "question",
        "tool_use_id": "t-still-open",
        "request_id": "t-still-open",
        "dismissed": True,
        "dismiss_reason": "closed",
    }
    assert broker._close_question_in_conversation(frame, START)


async def _question_answered_after_all(broker):
    frame = {"type": "user", "message": {"content": [answer("t-ask", "a")]}}
    broker._drop_question_closures(frame)


async def _delivery_failed(broker):
    assert broker._mark_user_turn_failed("u-card")


async def _delivery_active(broker):
    assert broker._mark_user_turn_active("u-card")


async def _delivery_state_from_frame(broker):
    broker._stamp_steering_state_from_frame({"type": "user_active", "id": "u-steer-pending"})


async def _delivery_accepted(broker):
    """The message is active already, so only the time of acceptance is new."""
    await broker._activate_user_turn({"msg_id": "u-steer", **stamp(80)})
    assert _row(broker, "u-steer").metadata["steering_accepted_at"]


async def _pending_messages_consumed(broker):
    await broker._activate_pending_user_turns_backstop()


async def _hydrated(broker):
    """A repair or an import reaches a running broker this way: the log replaces the rows."""
    broker._settings.session.resume_session_id = "native"
    broker.volundr_api_url = "http://forge.test"
    broker._settings.event_log_enabled = True
    broker._settings.history_hydration_enabled = True
    merged = [{**row, "content": f"{row['content']} (repaired)"} for row in every_kind_of_row()]
    with (
        patch("skuld.broker.fetch_durable_history", AsyncMock(return_value=[])),
        patch("skuld.broker.merge_history_turns", lambda *_: merged),
        patch.object(broker, "_get_http_client", AsyncMock()),
    ):
        await broker._hydrate_conversation_history()


async def _loaded_from_disk(broker):
    broker._conversation_turns[0].content = "as saved"
    broker._projection_copy.drop()
    broker._save_conversation_history()
    broker._conversation_turns[0].content = "old request"
    broker._projection_copy.read(broker, keep_seconds=KEEP)
    broker._load_conversation_history()


async def _refused_notification_removed(broker):
    BrokerForgeMcpHost._drop_local_turn(SimpleNamespace(_broker=broker), "card")


CHANGES = [
    _new_message,
    _new_hidden_row,
    _finished_turn,
    _question_closed,
    _question_answered_after_all,
    _delivery_failed,
    _delivery_active,
    _delivery_state_from_frame,
    _delivery_accepted,
    _pending_messages_consumed,
    _hydrated,
    _loaded_from_disk,
    _refused_notification_removed,
]


@pytest.mark.parametrize("change", CHANGES, ids=lambda change: change.__name__.strip("_"))
async def test_a_kept_copy_is_dropped_by_every_change(tmp_path, change):
    turns = [
        *every_kind_of_row(),
        agent("a-open", "", [call("t-still-open", 56, "AskUserQuestion", question="?")], 56),
        user("u-steer-pending", "wait", 60, metadata={"steering_state": "pending"}),
    ]
    broker = _broker(tmp_path, turns)
    kept = broker._projection_copy.read(broker, keep_seconds=KEEP)
    assert broker._projection_copy.read(broker, keep_seconds=0) is kept, "it is really kept"
    before = _snapshot(kept)

    await change(broker)

    after = broker._projection_copy.read(broker, keep_seconds=KEEP)
    assert after is not kept
    assert after == _build(broker)
    assert _snapshot(after) != before, "the change shows in the rows"


def _snapshot(projection) -> str:
    return repr((projection.rows, projection.revision))


async def test_nothing_is_kept_or_used_while_the_agent_writes(tmp_path):
    broker = _broker(tmp_path)
    broker._projection_copy.read(broker, keep_seconds=KEEP)
    write_open_turn(broker)

    first = broker._projection_copy.read(broker, keep_seconds=KEEP)
    broker._pending_assistant_parts.append(text("more", 64))
    second = broker._projection_copy.read(broker, keep_seconds=KEEP)

    assert not broker._projection_copy.held
    assert first.rows != second.rows
    assert second == _build(broker)


async def test_only_a_read_that_asks_makes_a_copy_and_it_expires(tmp_path):
    broker = _broker(tmp_path)
    broker._projection_copy.read(broker, keep_seconds=0)
    assert not broker._projection_copy.held

    broker._projection_copy.read(broker, keep_seconds=0.05)
    broker._projection_copy.read(broker, keep_seconds=0)
    assert broker._projection_copy.held
    await asyncio.sleep(0.2)
    assert not broker._projection_copy.held
    assert broker._projection_copy.counts() == {
        "built": 1,
        "used": 1,
        "too_large": 0,
        "shortened": 0,
        "held_bytes": 0,
    }


async def test_a_short_conversation_is_not_kept(tmp_path):
    broker = _broker(tmp_path, many_rows(9), min_turns=10)
    broker._projection_copy.read(broker, keep_seconds=KEEP)
    assert not broker._projection_copy.held


async def test_a_copy_over_the_limit_is_refused_logged_and_counted(tmp_path, caplog):
    broker = _broker(tmp_path, many_rows(50), max_bytes=1000)
    with caplog.at_level(logging.WARNING):
        projection = broker._projection_copy.read(broker, keep_seconds=KEEP)
    assert projection == _build(broker)
    assert not broker._projection_copy.held
    assert broker._projection_copy.counts()["too_large"] == 1
    assert "conversation_copy_max_bytes=1000" in caplog.text


# --- through Forge ---


async def test_reads_after_the_first_use_the_copy_and_answer_the_same(tmp_path):
    turns = every_kind_of_row()
    async with open_reads(make_broker(tmp_path, turns)) as reads:
        fresh = [(await reads.get(f"/turns/{row['id']}", context_after=3)).json() for row in turns]
    broker = _broker(tmp_path, turns)
    async with open_reads(broker) as reads:
        kept = [(await reads.get(f"/turns/{row['id']}", context_after=3)).json() for row in turns]
        for _ in range(2):  # reads must not write into the rows they share
            await reads.get()
            await reads.get(detail="shallow", limit=3)
            await reads.get(history_protocol=2, detail="shallow")
        assert broker._projection_copy.read(broker, keep_seconds=0) == _build(broker)
    assert kept == fresh
    counts = broker._projection_copy.counts()
    assert counts["built"] == 1 and counts["used"] >= len(turns) - 1


async def test_a_new_message_is_in_the_next_read(tmp_path):
    broker = _broker(tmp_path)
    async with open_reads(broker) as reads:
        assert (await reads.get("/turns/a-last", context_after=2)).json()["context_turns"] == []
        await _new_message(broker)
        body = (await reads.get("/turns/a-last", context_after=2)).json()
    assert [row["id"] for row in body["context_turns"]] == ["u-new"]


async def test_a_read_cannot_ask_for_more_time_than_the_broker_allows(tmp_path, caplog):
    broker = _broker(tmp_path, max_seconds=0.05)
    with caplog.at_level(logging.WARNING):
        broker._projection_copy.read(broker, keep_seconds=1e9)
    assert broker._projection_copy.counts()["shortened"] == 1
    assert "conversation_copy_max_seconds=0.05" in caplog.text
    await asyncio.sleep(0.2)
    assert not broker._projection_copy.held


async def test_forge_asks_for_no_more_copies_than_there_are_slots(tmp_path):
    slots = ConversationCopySlots(max_sessions=0)
    broker = _broker(tmp_path)
    async with open_reads(broker, router_options={"conversation_copies": slots}) as reads:
        await reads.get()
        assert "keep_seconds" not in reads.broker_calls[0][0]
    assert not broker._projection_copy.held
    assert slots.health() == {"limit": 0, "in_use": 0, "refused": 0}


@pytest.mark.parametrize(
    ("answer", "in_use"),
    [
        (None, 1),  # the made-up broker answers and holds a copy
        (httpx.ConnectError("refused"), 0),
        (httpx.Response(502, headers={"x-niuu-broker-unavailable": "connect"}), 0),
        (httpx.ReadTimeout("slow"), 1),
        (httpx.Response(500), 1),
    ],
)
async def test_what_a_read_leaves_in_the_slots(tmp_path, answer, in_use):
    def on_request(request):
        if isinstance(answer, Exception):
            raise answer
        return answer or request

    slots = ConversationCopySlots()
    turns = every_kind_of_row()
    async with open_reads(
        _broker(tmp_path, turns),
        durable=turns,
        router_options={"conversation_copies": slots},
        on_broker_request=on_request,
    ) as reads:
        await reads.get()
    assert slots.health()["in_use"] == in_use


async def test_an_unknown_message_in_a_short_session_gives_its_slot_back(tmp_path):
    slots = ConversationCopySlots()
    broker = _broker(tmp_path, min_turns=500)
    async with open_reads(broker, router_options={"conversation_copies": slots}) as reads:
        await reads.get(turn_id="nowhere")
    assert slots.health()["in_use"] == 0


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def test_slots_are_limited_freed_and_renewed(caplog):
    clock = _Clock()
    slots = ConversationCopySlots(max_sessions=2, seconds=100, clock=clock)
    a, b = slots.take("a"), slots.take("b")
    assert (a.seconds, b.seconds) == (100, 100)
    with caplog.at_level(logging.WARNING):
        assert [slots.take("c") for _ in range(3)] == [None] * 3
        slots.answered(a, 200, "none")  # short, or an agent is writing: no copy
        c = slots.take("c")
        assert slots.take("a") is None
    assert slots.health() == {"limit": 2, "in_use": 2, "refused": 4}
    assert caplog.text.count("conversation_copy_sessions") == 1, "not one for every read"

    clock.now = 90.0
    slots.answered(b, 200, "held")  # the broker's time starts at this read
    slots.lost(c)  # there may be a copy
    clock.now = 150.0
    assert slots.take("d") is None
    clock.now = 191.0
    assert slots.take("d") is not None


@pytest.mark.parametrize("status_code", [200, 404])
def test_an_older_broker_gives_its_slot_back(status_code):
    slots = ConversationCopySlots(max_sessions=1)
    slots.answered(slots.take("old"), status_code, None)
    assert slots.take("new") is not None


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("held_before", [True, False])
def test_polling_a_broker_that_is_gone_does_not_keep_its_slot(held_before, order):
    """Clients send several reads at once, so they overlap and end in any order."""
    clock = _Clock()
    slots = ConversationCopySlots(max_sessions=1, seconds=100, clock=clock)
    if held_before:
        slots.answered(slots.take("a"), 200, "held")
    for clock.now in (30.0, 60.0, 90.0, 120.0):
        pair = [slots.take("a"), slots.take("a")]
        for index in order:
            slots.unreached(pair[index])
        assert slots.health()["in_use"] == (held_before and clock.now < 100)


def test_overlapping_reads_never_use_more_slots_than_there_are():
    slots = ConversationCopySlots(max_sessions=1)
    older, newer = slots.take("a"), slots.take("a")
    slots.answered(older, 200, "none")
    assert slots.take("b") is None, "the newer read may still be answered with held"
    slots.answered(newer, 200, "held")
    assert slots.health()["in_use"] == 1


@pytest.mark.parametrize("newer", ["held", "no answer", "error"])
def test_a_late_none_does_not_free_the_slot_of_a_newer_copy(newer):
    """Without a good answer the newer read may have left a copy just as well."""
    slots = ConversationCopySlots(max_sessions=1)
    while_writing, afterwards = slots.take("a"), slots.take("a")
    if newer == "held":
        slots.answered(afterwards, 200, "held")
    elif newer == "no answer":
        slots.lost(afterwards)
    else:
        slots.answered(afterwards, 500, None)
    slots.answered(while_writing, 200, "none")
    assert slots.health()["in_use"] == 1
    assert slots.take("b") is None


async def test_the_counted_size_is_close_to_the_measured_one(tmp_path):
    turns = many_rows(2000)
    broker = _broker(tmp_path, turns)
    gc.collect()
    tracemalloc.start()
    try:
        broker._projection_copy.read(broker, keep_seconds=KEEP)
        gc.collect()
        measured, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    counted = broker._projection_copy.counts()["held_bytes"]
    assert 0.7 * measured < counted < 1.3 * measured
