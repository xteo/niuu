"""LEX-2929: a present-file card shows where the agent presented it.

The agent runs ``present-file`` inside a tool call, while its turn is still open. The
broker records the card at once and the agent's turn only when it ends, so every reader
used to show the card above everything the agent did in that turn. These tests drive a
real broker (stream-json frames, and the tmux transport's hook frames) through a turn of
tool, text, present-file, tool, text, and check the card sits between the two steps:

* in the live broadcast, the history endpoint while the turn runs and once it ends, and
  the WebSocket snapshot;
* in a rebuild from the durable log, after a crash mid-turn, and after a broker restart;
* with no duplicate or lost card and the same rows in every one of them.

They exercise behaviour only (no new module is imported), so they also run, and fail, on
the commit before the fix.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from starlette.websockets import WebSocket

from skuld import broker_api
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.conversation_models import ConversationTurn
from tests.test_skuld.test_broker_review_regressions import _broker
from tests.test_skuld.test_tmux_interactive_transport import FakeTmuxInteractiveTransport
from volundr.domain.models import SessionLogEntry
from volundr.domain.services.transcript_rebuild import rebuild_turns

PRESENT_COMMAND = "present-file ~/tmp/report.pdf --caption 'The report'"


# --------------------------------------------------------------------------- helpers


def _tool_use(call_id: str, command: str) -> dict:
    return {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
            ]
        },
    }


def _tool_result(call_id: str, output: str) -> dict:
    return {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": call_id, "content": output}]
        },
    }


def _text(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _result() -> dict:
    return {"type": "result", "subtype": "success", "result": "", "usage": {}}


def _new_broker(tmp_path: Path, monkeypatch) -> tuple[Broker, list[dict]]:
    """A broker with a durable log buffer, bound to the present-file route."""
    broker = _broker(tmp_path)
    broadcast: list[dict] = []

    async def record(frame: dict) -> None:
        broadcast.append(json.loads(json.dumps(frame, default=str)))

    broker._channels.broadcast = record
    monkeypatch.setattr(broker_api, "_broker_getter", lambda: broker)
    monkeypatch.setattr(broker_api, "_presented_staging_dir", lambda: tmp_path / "staging")
    monkeypatch.setattr(broker_api, "upload_presented_file", AsyncMock(return_value=None))
    monkeypatch.setattr(broker_api, "_schedule_presented_retry", lambda *a, **k: None)
    (tmp_path / "staging").mkdir(exist_ok=True)
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4 the report")
    return broker, broadcast


def _ask(broker: Broker, text: str) -> None:
    broker._append_turn(ConversationTurn(id=f"user-{text}", role="user", content=text))


async def _present(tmp_path: Path) -> dict:
    return await broker_api.present_file(
        {"path": str(tmp_path / "report.pdf"), "caption": "The report"}
    )


def _history(broker: Broker) -> list[dict]:
    return broker_api.conversation_rows(broker)


async def _http_history(broker: Broker) -> list[dict]:
    return (await broker_api.get_conversation_history())["turns"]


def _entries(broker: Broker) -> list[SessionLogEntry]:
    return [
        SessionLogEntry(
            session_id=broker.session_id,
            seq=entry["seq"],
            kind=entry["kind"],
            payload=entry["payload"],
            request_id=entry.get("request_id"),
            ts=datetime.fromisoformat(entry["ts"]),
        )
        for entry in broker._event_log_buffer
    ]


def _shape(turns: list[dict]) -> list[tuple[str, list[str]]]:
    """Each row as ``(kind, its call ids and texts)``: ``card`` or the row's role."""
    shape = []
    for turn in turns:
        is_card = bool((turn.get("metadata") or {}).get("present_file"))
        items = []
        for part in turn.get("parts") or []:
            if part.get("type") == "tool_use":
                items.append(part["id"] if not is_card else "card")
            elif part.get("type") == "tool_result":
                items.append(f"result:{part['tool_use_id']}")
            elif part.get("type") == "text" and part.get("text"):
                items.append(part["text"])
        if turn.get("role") == "user":
            items = [turn.get("content", "")]
        shape.append(("card" if is_card else turn["role"], items))
    return shape


def _ids(turns: list[dict]) -> list[str]:
    return [str(turn["id"]) for turn in turns]


BEFORE = ["t1", "result:t1", "I looked at the images.", "t2", "result:t2"]
AFTER = ["t3", "result:t3", "Here is the report."]
SETTLED = [
    ("user", ["make the report"]),
    ("assistant", BEFORE),
    ("card", ["card"]),
    ("assistant", AFTER),
]


async def _run_turn(broker: Broker, tmp_path: Path, *, until: str = "end") -> dict:
    """tool, text, present-file (inside its Bash call), tool, text."""
    _ask(broker, "make the report")
    await broker._handle_cli_event(_tool_use("t1", "ls ~/shots"))
    await broker._handle_cli_event(_tool_result("t1", "a.png b.png"))
    await broker._handle_cli_event(_text("I looked at the images."))
    await broker._handle_cli_event(_tool_use("t2", PRESENT_COMMAND))
    presented = await _present(tmp_path)
    await broker._handle_cli_event(_tool_result("t2", "presented"))
    if until == "presented":
        return presented
    await broker._handle_cli_event(_tool_use("t3", "rm -f ~/tmp/old.pdf"))
    await broker._handle_cli_event(_tool_result("t3", ""))
    await broker._handle_cli_event(_text("Here is the report."))
    if until == "crash":
        return presented
    await broker._handle_cli_event(_result())
    return presented


# --------------------------------------------------------------------------- stream-json


@pytest.mark.asyncio
async def test_card_sits_between_the_steps_live_in_history_and_in_the_rebuild(
    tmp_path, monkeypatch
):
    broker, broadcast = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path)

    # Live broadcast: the card goes out after the presenting call, before the next step.
    order = []
    for frame in broadcast:
        if frame.get("type") == "conversation.turn":
            order.append("card")
        for block in (frame.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                order.append(block["id"])
    assert order == ["t1", "t2", "card", "t3"]

    # History (the in-memory rows and the HTTP endpoint) once the turn ended.
    history = _history(broker)
    assert _shape(history) == SETTLED
    assert _shape(await _http_history(broker)) == SETTLED

    # The durable log rebuilds the same rows, with the same ids: no card lost or doubled,
    # and the same turn count as the live history.
    rebuilt = rebuild_turns(_entries(broker)).turns
    assert _shape(rebuilt) == SETTLED
    assert _ids(rebuilt) == _ids(history)


@pytest.mark.asyncio
async def test_card_sits_between_the_steps_while_the_turn_runs(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path, until="presented")

    running = await _http_history(broker)
    # The work before the card is its own row; the open turn continues after the card.
    assert _shape(running)[:3] == SETTLED[:3]
    assert running[-1].get("in_progress") is True
    assert _shape(running)[3] == ("assistant", [])
    before_id = running[1]["id"]

    await broker._handle_cli_event(_tool_use("t3", "rm -f ~/tmp/old.pdf"))
    running = await _http_history(broker)
    assert _shape(running) == [*SETTLED[:3], ("assistant", ["t3"])]
    assert running[1]["id"] == before_id
    assert sum(1 for turn in running if turn.get("in_progress")) == 1

    await broker._handle_cli_event(_tool_result("t3", ""))
    await broker._handle_cli_event(_text("Here is the report."))
    await broker._handle_cli_event(_result())
    settled = await _http_history(broker)
    assert _shape(settled) == SETTLED
    # The row before the card keeps its id from the running turn to the finished one.
    assert settled[1]["id"] == before_id


@pytest.mark.asyncio
async def test_websocket_snapshot_places_the_card(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path)

    sent: list[dict] = []
    socket = WebSocket(
        {"type": "websocket", "headers": [], "query_string": b""},
        AsyncMock(
            side_effect=[
                {"type": "websocket.connect"},
                {"type": "websocket.disconnect", "code": 1000},
            ]
        ),
        AsyncMock(side_effect=sent.append),
    )
    await broker.handle_websocket(socket)
    frames = [json.loads(x["text"]) for x in sent if x.get("type") == "websocket.send"]
    snapshot = next(x for x in frames if x.get("type") == "conversation_history")
    assert _shape(snapshot["turns"]) == SETTLED


@pytest.mark.asyncio
async def test_crash_mid_turn_rebuilds_the_work_before_the_card(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path, until="crash")

    # The broker dies before the turn ends: only the durable log is left.
    rebuilt = rebuild_turns(_entries(broker)).turns
    assert _shape(rebuilt) == SETTLED
    assert rebuilt[-1]["metadata"]["status"] == "interrupted"
    # The row before the card has the id the live history gave it.
    live = _history(broker)
    assert rebuilt[1]["id"] == live[1]["id"]


@pytest.mark.asyncio
async def test_broker_restart_keeps_the_card_in_place(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path)
    before = _history(broker)

    restarted = Broker(
        SkuldSettings(
            session={"id": "review-session", "workspace_dir": str(tmp_path)},
            volundr_api_url="http://forge.test",
        )
    )
    restarted._load_conversation_history()
    after = _history(restarted)
    assert _shape(after) == SETTLED
    assert _ids(after) == _ids(before)
    # Saving and loading again changes nothing.
    restarted._save_conversation_history()
    restarted._load_conversation_history()
    assert _ids(_history(restarted)) == _ids(before)


@pytest.mark.asyncio
async def test_interrupted_turn_on_broker_stop_keeps_the_card_in_place(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    await _run_turn(broker, tmp_path, until="crash")

    await broker._interrupt_open_turn("broker_stop")
    live = _history(broker)
    assert _shape(live) == SETTLED
    rebuilt = rebuild_turns(_entries(broker)).turns
    assert _ids(rebuilt) == _ids(live)


@pytest.mark.asyncio
async def test_idle_present_file_stays_after_the_last_turn(tmp_path, monkeypatch):
    broker, broadcast = _new_broker(tmp_path, monkeypatch)
    _ask(broker, "make the report")
    await broker._handle_cli_event(_text("Done."))
    await broker._handle_cli_event(_result())

    await _present(tmp_path)

    history = _history(broker)
    assert _shape(history) == [
        ("user", ["make the report"]),
        ("assistant", ["Done."]),
        ("card", ["card"]),
    ]
    card = history[-1]
    # Exactly the card the broker always recorded: nothing was anchored or moved.
    assert "present_file_anchor" not in card["metadata"]
    assert "present_file_placement" not in card["metadata"]
    assert _ids(rebuild_turns(_entries(broker)).turns) == _ids(history)
    assert sum(1 for f in broadcast if f.get("type") == "conversation.turn") == 1


@pytest.mark.asyncio
async def test_two_cards_in_one_turn_keep_their_order(tmp_path, monkeypatch):
    broker, _ = _new_broker(tmp_path, monkeypatch)
    _ask(broker, "two files")
    await broker._handle_cli_event(_tool_use("a", "present-file ~/tmp/report.pdf"))
    await _present(tmp_path)
    await broker._handle_cli_event(_tool_result("a", "ok"))
    await broker._handle_cli_event(_text("And the second one."))
    await broker._handle_cli_event(_tool_use("b", "present-file ~/tmp/report.pdf"))
    await _present(tmp_path)
    await broker._handle_cli_event(_tool_result("b", "ok"))
    await broker._handle_cli_event(_text("Both are above."))
    await broker._handle_cli_event(_result())

    expected = [
        ("user", ["two files"]),
        ("assistant", ["a", "result:a"]),
        ("card", ["card"]),
        ("assistant", ["And the second one.", "b", "result:b"]),
        ("card", ["card"]),
        ("assistant", ["Both are above."]),
    ]
    history = _history(broker)
    assert _shape(history) == expected
    rebuilt = rebuild_turns(_entries(broker)).turns
    assert _shape(rebuilt) == expected
    assert _ids(rebuilt) == _ids(history)
    assert len(set(_ids(history))) == len(history)


# --------------------------------------------------------------------------- tmux hooks


@pytest.mark.asyncio
async def test_tmux_hook_turn_places_the_card(tmp_path, monkeypatch):
    """Claude Code in tmux: tool calls arrive as Pre/PostToolUse hooks, prose as display."""
    broker, _ = _new_broker(tmp_path, monkeypatch)
    transport = FakeTmuxInteractiveTransport(str(tmp_path), sdk_port=8081)
    transport.on_event(broker._handle_cli_event)

    async def hook(payload: dict[str, Any]) -> None:
        await transport.handle_claude_hook(payload)

    async def call(call_id: str, command: str, output: str, *, present: bool = False) -> None:
        await hook(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_use_id": call_id,
                "tool_input": {"command": command},
            }
        )
        if present:
            await _present(tmp_path)
        await hook(
            {
                "hook_event_name": "PostToolUse",
                "tool_use_id": call_id,
                "tool_response": {"stdout": output, "stderr": "", "interrupted": False},
            }
        )

    _ask(broker, "make the report")
    await hook({"hook_event_name": "UserPromptSubmit", "prompt": "make the report"})
    await call("t1", "ls ~/shots", "a.png b.png")
    await call("t2", PRESENT_COMMAND, "presented", present=True)
    running = await _http_history(broker)
    assert [kind for kind, _ in _shape(running)] == ["user", "assistant", "card", "assistant"]
    assert "t2" in _shape(running)[1][1]

    await call("t3", "rm -f ~/tmp/old.pdf", "")
    await hook(
        {
            "hook_event_name": "MessageDisplay",
            "message_id": "m-1",
            "index": 0,
            "final": True,
            "delta": "Here is the report.",
        }
    )
    await hook({"hook_event_name": "Stop", "last_assistant_message": "Here is the report."})

    history = _history(broker)
    kinds = [kind for kind, _ in _shape(history)]
    assert kinds == ["user", "assistant", "card", "assistant"]
    before, after = _shape(history)[1][1], _shape(history)[3][1]
    assert before[:1] == ["t1"] and "t2" in before and "result:t2" in before
    assert after[0] == "t3" and "Here is the report." in after
    rebuilt = rebuild_turns(_entries(broker)).turns
    assert _shape(rebuilt) == _shape(history)
    assert _ids(rebuilt) == _ids(history)
