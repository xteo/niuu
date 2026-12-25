"""LEX-3940: an old ``limit``/``before`` read carries only its window from broker to Forge."""

from __future__ import annotations

import itertools
import json
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
import pytest

from niuu.domain.conversation_timeline import project_timeline
from niuu.domain.text_projection import projection_revision
from skuld import broker_api
from skuld.conversation_shallow import elide_turns, shallow_revision
from tests.support.conversation_reads import (
    HEAVY,
    agent,
    answer,
    call,
    comparable,
    every_kind_of_row,
    make_broker,
    many_rows,
    open_reads,
    user,
)


def _without_window(request: httpx.Request) -> httpx.Request:
    params = [(k, v) for k, v in request.url.params.multi_items() if k != "legacy_window"]
    return httpx.Request(request.method, request.url.copy_with(params=params))


@pytest.mark.parametrize("detail", ["full", "shallow"])
async def test_only_the_window_leaves_the_broker(tmp_path, detail):
    turns = many_rows(400)
    async with open_reads(make_broker(tmp_path, turns)) as reads:
        window = (await reads.get(detail=detail, limit=5, before=100)).json()
        whole = (await reads.get(detail=detail)).json()

    [(_, window_bytes), (_, whole_bytes)] = reads.broker_calls
    assert window_bytes < whole_bytes / 20
    assert window["turns"] == whole["turns"][295:300]
    assert (window["total_turns"], window["window_offset"]) == (400, 295)
    assert window["projection_revision"] == whole["projection_revision"]
    assert window["_prep"]["turns"] == whole["_prep"]["turns"] == 400


async def test_every_window_is_the_one_forge_used_to_cut(tmp_path):
    turns = every_kind_of_row()
    limits, skipped, sizes = (1, 2, 7, 500), (0, 1, 9, 17, 18, 19, 500), (0, 3000)
    windows = [
        {"detail": detail, "limit": limit, "before": before, "max_bytes": size}
        for detail, limit, before, size in itertools.product(
            ("full", "shallow"), limits, skipped, sizes
        )
    ]
    broker = make_broker(tmp_path, turns)
    async with open_reads(broker, durable=turns) as reads:
        new = [comparable(await reads.get(**window)) for window in windows]
    async with open_reads(broker, durable=turns, on_broker_request=_without_window) as reads:
        old = [comparable(await reads.get(**window)) for window in windows]
    # The first answer starts the count of the durable turns; its timing key says so.
    assert [_body(a) for a in new] == [_body(a) for a in old]


def _body(answered: dict) -> dict:
    body = json.loads(answered["body"])
    body["_prep"].pop("fault_c_cached", None)
    body["_prep"].pop("fault_c_optimistic", None)
    return {**answered, "body": list(body.items())}


async def test_a_window_is_not_mistaken_for_a_broker_behind_the_log(tmp_path):
    """Live or durable is decided on the complete listing, not on the few rows sent."""
    turns = every_kind_of_row()
    async with open_reads(make_broker(tmp_path, turns), durable=turns) as reads:
        rows = (await reads.get(detail="shallow")).json()["turns"]
        for before in (0, 6, 500):
            for _ in range(200):
                body = (await reads.get(detail="shallow", limit=1, before=before)).json()
                if "fault_c_cached" in body["_prep"]:
                    break
            assert "volundr_fetch_ms" in body["_prep"], "the live listing answered"
            assert body["total_turns"] == len(rows)
            end = max(0, len(rows) - before)
            assert body["turns"] == rows[max(0, end - 1) : end]


@pytest.mark.parametrize(
    "params",
    [
        {"legacy_window": 1},
        {"legacy_window": 1, "limit": 3, "before": -1},
        {"legacy_window": 1, "limit": 3, "turn_id": "u-legacy"},
        {"legacy_window": 1, "limit": 3, "history_protocol": 2},
    ],
)
async def test_the_broker_refuses_a_window_it_cannot_cut(tmp_path, params):
    async with _broker_client(tmp_path) as client:
        response = await client.get("/api/conversation/history", params=params)
    assert response.status_code == 400


async def test_a_limit_from_an_older_forge_still_gets_the_whole_listing(tmp_path):
    async with _broker_client(tmp_path) as client:
        whole = (await client.get("/api/conversation/history")).json()
        limited = (await client.get("/api/conversation/history", params={"limit": 2})).json()
    assert limited["turns"] == whole["turns"]
    assert "_listing" not in limited


@asynccontextmanager
async def _broker_client(tmp_path):
    broker = make_broker(tmp_path, every_kind_of_row())
    with patch.object(broker_api, "_broker_getter", lambda: broker):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=broker_api.app), base_url="http://broker.test"
        ) as client:
            yield client


@pytest.mark.parametrize(
    "turns",
    [
        [],
        every_kind_of_row(),
        [user("u", "x")],
        # The only stamp sits on a result that loses it when elided, and on one that keeps it.
        [agent("a", "x", [call("t"), answer("t", HEAVY, 3)])],
        [agent("a", "x", [call("t"), answer("t", "short", 3)])],
    ],
)
def test_shallow_revision_is_the_revision_of_the_elided_rows(turns):
    rows = project_timeline(turns, "session")
    assert shallow_revision(rows) == projection_revision(elide_turns(rows))
