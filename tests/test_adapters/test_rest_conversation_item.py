"""LEX-3940: one message with its place and its surroundings, from one build."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest

import tests.support.conversation_reads as support
from skuld import broker_api
from tests.support.conversation_reads import (
    HEAVY,
    SESSION_ID,
    START,
    FailingBroker,
    agent,
    answer,
    answers,
    call,
    every_kind_of_row,
    failing_brokers,
    log_entries,
    make_broker,
    many_rows,
    open_reads,
    text,
    unreadable_result,
    user,
    write_open_turn,
)
from volundr.domain.models import SessionLogEntry

NEW_BROKER_PARAMS = ("position", "context_after", "legacy_window")


def _forget_new_params(request: httpx.Request) -> httpx.Request:
    """A broker from before LEX-3940 does not know these and ignores them."""
    params = [(k, v) for k, v in request.url.params.multi_items() if k not in NEW_BROKER_PARAMS]
    return httpx.Request(request.method, request.url.copy_with(params=params))


async def _listing(reads) -> list[dict]:
    return (await reads.get(detail="shallow")).json()["turns"]


async def test_a_message_and_its_place_come_from_one_broker_read(tmp_path):
    async with open_reads(make_broker(tmp_path, every_kind_of_row())) as reads:
        rows = await _listing(reads)
        reads.broker_calls.clear()
        body = (await reads.get(f"/turns/{rows[4]['id']}")).json()

    assert (body["index"], body["total_turns"]) == (4, len(rows))
    assert len(reads.broker_calls) == 1
    # The broker sent the message, not the conversation.
    assert reads.broker_calls[0][1] < 5000


@pytest.mark.parametrize("old_broker", [False, True])
@pytest.mark.parametrize("live", [True, False])
async def test_context_is_the_listing_after_the_message(tmp_path, live, old_broker):
    turns = every_kind_of_row()
    broker = make_broker(tmp_path, turns) if live else None
    if broker is not None:
        write_open_turn(broker)
    change = _forget_new_params if old_broker else None
    async with open_reads(broker, durable=turns, on_broker_request=change) as reads:
        rows = await _listing(reads)
        hidden = 0
        for index, row in enumerate(rows):
            plain = (await reads.get(f"/turns/{row['id']}")).json()
            body = (await reads.get(f"/turns/{row['id']}", context_after=4)).json()
            context = body.pop("context_turns")
            assert body == plain and "context_turns" not in plain
            assert body["index"] == index
            # The very rows the listing has there: elided alike, and a hidden row still says so.
            assert context == rows[index + 1 : index + 5]
            hidden += sum(turn.get("visibility") == "internal" for turn in context)
        assert context == [], "nothing follows the last row"
        assert hidden == 4


async def test_the_message_is_complete_and_its_context_shallow(tmp_path):
    turns = [
        agent("a", "one", [call("t1"), answer("t1", HEAVY)]),
        agent("b", "two", [call("t2"), answer("t2", HEAVY)]),
    ]
    async with open_reads(make_broker(tmp_path, turns)) as reads:
        body = (await reads.get("/turns/a", context_after=1)).json()

    assert body["turn"]["parts"][1]["content"] == HEAVY
    [following] = body["context_turns"]
    assert following["parts"][1]["truncated"] is True and "content" not in following["parts"][1]


async def test_a_source_turn_id_leads_to_its_last_row_and_what_follows(tmp_path):
    async with open_reads(make_broker(tmp_path, every_kind_of_row())) as reads:
        rows = await _listing(reads)
        body = (await reads.get("/turns/a-split", context_after=1)).json()

    assert body["requested_turn_id"] == "a-split" != body["turn"]["id"]
    assert body["turn"]["content"] == "second\n\nthird"
    assert body["context_turns"] == rows[body["index"] + 1 : body["index"] + 2]


async def test_the_next_row_always_comes_whole_and_the_budget_drops_the_far_ones(tmp_path):
    big = "w" * 6000
    turns = [user("m", "here"), *(agent(f"r{i}", big, [text(big)]) for i in range(4))]
    options = {"history_max_bytes": 5000}
    async with open_reads(make_broker(tmp_path, turns), router_options=options) as reads:
        body = (await reads.get("/turns/m", context_after=4)).json()
    # An empty list means that nothing follows, so one row over the budget still comes.
    assert [row["id"] for row in body["context_turns"]] == ["r0"]
    assert body["index"] + 1 + len(body["context_turns"]) < body["total_turns"]

    options = {"history_max_bytes": 30_000}
    async with open_reads(make_broker(tmp_path, turns), router_options=options) as reads:
        body = (await reads.get("/turns/m", context_after=4)).json()
    assert [row["id"] for row in body["context_turns"]] == ["r0", "r1"]


@pytest.mark.parametrize("wanted", [0, -1, 16, "x"])
async def test_context_after_outside_its_range_is_refused(tmp_path, wanted):
    async with open_reads(make_broker(tmp_path, every_kind_of_row())) as reads:
        response = await reads.get("/turns/u-legacy", context_after=wanted)
    assert response.status_code == 422


async def test_place_and_context_follow_the_durable_listing_when_it_is_ahead(tmp_path):
    """A resumed broker that is behind the log: listings come from the log, so the place does."""
    live = [user("u1", "a"), agent("a1", "b", []), user("only-live", "c")]
    durable = [
        user("u0", "earlier"),
        user("u1", "a"),
        agent("a1", "b", []),
        user("u2", "later"),
        agent("a2", "end", []),
    ]
    async with open_reads(make_broker(tmp_path, live), durable=durable) as reads:
        await reads.get(detail="shallow")  # starts the count of the durable turns
        for _ in range(200):
            if [row["id"] for row in await _listing(reads)][0] == "u0":
                break
        body = (await reads.get("/turns/u1", context_after=4)).json()
        gone = (await reads.get("/turns/only-live", context_after=4)).json()

    assert (body["index"], body["total_turns"]) == (1, 5)
    assert [row["id"] for row in body["context_turns"]] == ["a1", "u2", "a2"]
    # The message is not in the listing: no place, so nothing is said about what follows.
    assert gone["index"] is None and gone["turn"]["id"] == "only-live"
    assert "context_turns" not in gone


async def test_a_message_the_broker_lost_comes_from_the_log(tmp_path):
    live = every_kind_of_row()[:3]
    async with open_reads(make_broker(tmp_path, live), durable=every_kind_of_row()) as reads:
        body = (await reads.get("/turns/a-last", context_after=2)).json()
        unknown = await reads.get("/turns/nowhere", context_after=2)
    assert body["turn"]["content"] == "the end"
    # The listing that is served now does not have it, so nothing is said about its place.
    assert body["index"] is None and "context_turns" not in body
    assert unknown.status_code == 404


@pytest.mark.parametrize("live", [True, False])
async def test_a_tool_result_that_is_not_valid_unicode_changes_no_source(tmp_path, live):
    """Its size could not be measured, so the broker failed every shallow read and the
    listing came from the log while the message came from the broker."""
    halves = agent("a-halves", "look", [call("t-h"), answer("t-h", "\ud83d\ude00" * 1000)])
    turns = [unreadable_result(), halves, *every_kind_of_row()]
    broker = make_broker(tmp_path, turns) if live else None
    async with open_reads(broker, durable=turns[4:] if live else turns) as reads:
        rows = await _listing(reads)
        assert len(rows) > len(turns), "the complete listing"
        window = (await reads.get(detail="shallow", limit=len(rows))).json()["turns"]
        page = (await reads.get(detail="shallow", history_protocol=2, limit=2)).json()["turns"]
        body = (await reads.get("/turns/a-unreadable", context_after=1)).json()
    assert window == rows and page == rows[-2:]
    assert body["turn"]["parts"][1]["content"] == "\ufffd" + HEAVY
    assert (body["index"], body["context_turns"]) == (0, rows[1:2])


@pytest.mark.parametrize("name", ["slow once", "error once", "proxy: slow once"])
async def test_a_broker_that_fails_once_still_gives_the_place(tmp_path, name):
    """The next window comes from that broker, so the place must not come from the log,
    which can cut the same conversation differently."""
    turns = every_kind_of_row()
    failing = FailingBroker(failing_brokers()[name][0], once=True)
    async with open_reads(
        make_broker(tmp_path, turns), durable=turns[2:], on_broker_request=failing
    ) as reads:
        body = (await reads.get("/turns/u-timed", context_after=2)).json()
        rows = await _listing(reads)
    assert rows[body["index"]]["id"] == "u-timed"
    assert body["total_turns"] == len(rows)
    assert body["context_turns"] == rows[body["index"] + 1 : body["index"] + 3]


@pytest.mark.parametrize("name", ["gone", "proxy: gone"])
async def test_a_session_whose_broker_is_gone_has_the_place_in_its_log(tmp_path, name):
    turns = every_kind_of_row()
    failing = FailingBroker(failing_brokers()[name][0], once=False)
    async with open_reads(
        make_broker(tmp_path, turns), durable=turns[2:], on_broker_request=failing
    ) as reads:
        body = (await reads.get("/turns/u-timed", context_after=2)).json()
        rows = await _listing(reads)
    assert rows[body["index"]]["id"] == "u-timed"
    assert body["context_turns"] == rows[body["index"] + 1 : body["index"] + 3]


@pytest.mark.parametrize("raw_frames", [False, True])
async def test_a_stopped_session_reads_its_log_once_for_every_message(tmp_path, raw_frames):
    """The first read rebuilds; each later one takes the listing kept from it, and only the
    heavy tool bodies of its own message from the log."""
    entries = _raw_log(30) if raw_frames else log_entries(many_rows(60))
    async with open_reads(None, entries=entries) as reads:
        full = (await reads.get(detail="full")).json()["turns"]
        rebuild = reads.archive._load_event_log_transcript
        rebuilds = []

        async def counted(*args, **kwargs):
            rebuilds.append(args)
            return await rebuild(*args, **kwargs)

        with patch.object(reads.archive, "_load_event_log_transcript", counted):
            for index, turn in enumerate(full):
                body = (await reads.get(f"/turns/{turn['id']}", context_after=2)).json()
                assert body["turn"] == turn
                assert (body["index"], body["total_turns"]) == (index, len(full))
                following = [row["id"] for row in full[index + 1 : index + 3]]
                assert [row["id"] for row in body["context_turns"]] == following
    assert len(rebuilds) == 1
    assert any(len(str(turn)) > 1500 for turn in full)


def _raw_log(calls: int) -> list[SessionLogEntry]:
    """A session that never finished a turn: its messages exist only as raw frames."""
    frames: list[tuple[str, dict]] = [("user", {"uuid": "u", "message": {"content": "go"}})]
    for n in range(calls):
        frames += [
            ("assistant", {"message": {"content": [call(f"c{n}", command="cat " + "f" * 1500)]}}),
            ("user", {"message": {"content": [answer(f"c{n}", f"{n} {HEAVY}")]}}),
        ]
        if n % 10 == 9:
            frames.append(("result", {"result": "", "usage": {}}))
    return [
        SessionLogEntry(
            session_id=SESSION_ID,
            seq=seq,
            kind=kind,
            payload={"type": kind, **payload},
            ts=START + timedelta(seconds=seq),
            role=None,
        )
        for seq, (kind, payload) in enumerate(frames, 1)
    ]


async def test_the_read_time_is_in_the_header(tmp_path):
    async with open_reads(make_broker(tmp_path, every_kind_of_row())) as reads:
        response = await reads.get("/turns/u-legacy")
    assert float(response.headers["x-forge-read-ms"]) > 0


@pytest.mark.parametrize(
    "params",
    [
        {"position": 1},
        {"context_after": 2, "turn_id": "u-legacy"},
        {"position": 1, "context_after": -1, "turn_id": "u-legacy"},
    ],
)
async def test_the_broker_refuses_a_half_asked_place(tmp_path, params):
    broker = make_broker(tmp_path, every_kind_of_row())
    with patch.object(broker_api, "_broker_getter", lambda: broker):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=broker_api.app), base_url="http://broker.test"
        ) as client:
            response = await client.get("/api/conversation/history", params=params)
    assert response.status_code == 400


async def test_every_old_request_answers_the_same_with_an_old_and_a_new_broker(tmp_path):
    """The path for an older broker is the one from before LEX-3940: same bytes on both."""
    new = await answers(tmp_path)
    real = support.open_reads
    try:
        support.open_reads = lambda *a, **kw: real(
            *a, **{"on_broker_request": _forget_new_params, **kw}
        )
        old = await answers(tmp_path)
    finally:
        support.open_reads = real
    assert {key: new[key] for key in old if new[key] != old[key]} == {}
    assert {entry["status"] for entry in old.values()} >= {200, 400, 404, 422}
