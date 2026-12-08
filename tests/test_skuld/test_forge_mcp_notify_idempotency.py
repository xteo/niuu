# ruff: noqa: F811  (pytest fixtures imported from the broker tests)
"""The broker's notify with an idempotency_key (LEX-3058, forge-notify --idempotency-key).

A keyed notify gets a turn id derived from the session and the key, so a retry finds the
turn it recorded and returns it (state=duplicate) instead of recording a second one, and
Forge's projection (which derives the notification id from the turn id) dedupes too.
"""

from __future__ import annotations

import asyncio

import httpx

from niuu.domain.notifications import draft_from_log_payload
from skuld.forge_mcp.host import keyed_notification_turn_id
from tests.test_skuld.test_forge_mcp_broker import (  # noqa: F401  (fixtures)
    NOTIFY,
    SESSION_ID,
    FakeForge,
    _call,
    flushing,
    forge,
)
from tests.test_skuld.test_forge_mcp_notify_attachments import (  # noqa: F401
    MD_ID,
    STAGE,
    _stage,
    _staged_answer,
    _staging_dir,
)


def _turns(forge: FakeForge) -> list[dict]:
    return [e for e in forge.logged if e["payload"].get("type") == "conversation.turn"]


async def test_a_retry_with_the_same_key_returns_the_recorded_notification(flushing, forge) -> None:
    first = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})
    again = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "digest-1400"})

    assert first["isError"] is False and again["isError"] is False, (first, again)
    recorded, repeated = first["structuredContent"], again["structuredContent"]
    assert recorded["state"] in ("committed", "pending")
    assert repeated["state"] == "duplicate"
    assert repeated["notification_id"] == recorded["notification_id"]
    assert (
        repeated["turn_id"]
        == recorded["turn_id"]
        == keyed_notification_turn_id(SESSION_ID, "digest-1400")
    )
    [entry] = _turns(forge)
    turn_id, draft = draft_from_log_payload(entry["payload"])
    assert turn_id == recorded["turn_id"] and draft.title == NOTIFY["title"]


async def test_different_keys_and_no_key_each_record(flushing, forge) -> None:
    a = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "a"})
    b = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "b"})
    plain = await _call(flushing, "notify", NOTIFY)
    plain_again = await _call(flushing, "notify", NOTIFY)
    ids = {r["structuredContent"]["notification_id"] for r in (a, b, plain, plain_again)}
    assert len(ids) == 4
    assert len(_turns(forge)) == 4


async def test_concurrent_retries_record_once(flushing, forge) -> None:
    results = await asyncio.gather(
        *(_call(flushing, "notify", {**NOTIFY, "idempotency_key": "cron-0600"}) for _ in range(3))
    )
    states = sorted(r["structuredContent"]["state"] for r in results)
    assert states.count("duplicate") == 2
    assert len({r["structuredContent"]["notification_id"] for r in results}) == 1
    assert len(_turns(forge)) == 1


async def test_a_duplicate_lists_the_attachments_it_recorded(flushing, forge) -> None:
    _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
    forge.routes[("POST", STAGE)] = _staged_answer
    args = {**NOTIFY, "attachments": [{"file_id": MD_ID}], "idempotency_key": "k1"}
    first = await _call(flushing, "notify", args)
    stages = sum(1 for r in forge.requests if r.url.path == STAGE)
    again = await _call(flushing, "notify", args)

    assert first["isError"] is False, first
    assert again["structuredContent"]["attachments"] == [
        {"index": 0, "file_id": MD_ID, "role": "primary"}
    ]
    # The retry stages nothing new with Forge.
    assert sum(1 for r in forge.requests if r.url.path == STAGE) == stages


async def test_the_key_is_validated(flushing, forge) -> None:
    result = await _call(flushing, "notify", {**NOTIFY, "idempotency_key": "has space"})
    assert result["isError"] is True
    error = result["structuredContent"]["error"]
    assert error["status"] == 422 and error["code"] == "validation"
    assert error["fields"][0]["field"] == "idempotency_key"
    assert _turns(forge) == []


async def test_a_forge_refusal_carries_its_status_and_code(flushing, forge) -> None:
    _stage(flushing, MD_ID, b"# digest", name="digest.md", durable=True)
    forge.routes[("POST", STAGE)] = lambda r: httpx.Response(
        413,
        json={"detail": {"code": "attachment_too_large", "message": "attachments[0] is big"}},
    )
    result = await _call(flushing, "notify", {**NOTIFY, "attachments": [{"file_id": MD_ID}]})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == {
        "status": 413,
        "code": "attachment_too_large",
        "detail": "attachment_too_large: attachments[0] is big",
    }
