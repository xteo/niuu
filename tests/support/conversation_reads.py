"""One made-up conversation with every kind of row, served by a real broker behind a real Forge.

``open_reads`` wires Forge's router to a broker app in the same process (or to the durable
log of a stopped session) and ``OLD_REQUESTS`` lists the conversation reads that clients
already send. Run as a module it writes every answer to a file, so two versions of the code
can be compared: ``python -m tests.support.conversation_reads out.json``.

It uses nothing that was added together with it, so it also runs on older code.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi import FastAPI

from niuu.domain.conversation_timeline import TIMELINE_KEY, observation
from niuu.domain.text_projection import REPAIR_KEY
from skuld import broker_api
from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.conversation_models import ConversationTurn, turn_record
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.test_adapters.test_rest_conversation_fallback import (
    InMemoryEventLog,
    _archive_store,
    _NoWorkspaceStorage,
)
from volundr.adapters.inbound import rest
from volundr.adapters.inbound.durable_transcripts import DurableTranscripts
from volundr.domain.models import Session, SessionLogEntry, SessionStatus
from volundr.domain.services import SessionArchiveService, SessionService

SESSION_ID = UUID("5d3f3f0e-6f5d-4f0e-9d53-0d7f3a1c2b10")
START = datetime(2026, 1, 1, tzinfo=UTC)
HEAVY = "line of output\n" * 200


def at(seq: int) -> str:
    return (START + timedelta(seconds=seq)).isoformat()


def stamp(seq: int) -> dict:
    return {TIMELINE_KEY: observation(seq, at(seq))}


def user(turn_id: str, text: str, seq: int | None = None, **extra: Any) -> dict:
    return {
        "id": turn_id,
        "role": "user",
        "content": text,
        "created_at": at(seq or 0),
        "metadata": {**(stamp(seq) if seq else {}), **extra.pop("metadata", {})},
        **extra,
    }


def agent(turn_id: str, text: str, parts: list[dict], seq: int = 0, **extra: Any) -> dict:
    return {
        "id": turn_id,
        "role": "assistant",
        "content": text,
        "parts": parts,
        "created_at": at(seq),
        **extra,
    }


def call(call_id: str, seq: int | None = None, tool: str = "Bash", /, **tool_input: Any) -> dict:
    return {
        "type": "tool_use",
        "id": call_id,
        "name": tool,
        "input": tool_input or {"command": "ls"},
        **(stamp(seq) if seq else {}),
    }


def answer(call_id: str, content: Any, seq: int | None = None) -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": content,
        "is_error": False,
        "ended_at": at(seq or 0),
        **(stamp(seq) if seq else {}),
    }


def text(value: str, seq: int | None = None) -> dict:
    return {"type": "text", "text": value, **(stamp(seq) if seq else {})}


def every_kind_of_row() -> list[dict]:
    """Stored turns, oldest first."""
    image = json.dumps(
        {
            "type": "image",
            "file": {
                "base64": "QUJD" * 600,
                "type": "image/png",
                "dimensions": {"displayWidth": 640, "displayHeight": 480},
            },
        }
    )
    question = {"questions": [{"question": "Which one?", "options": ["a", "b"]}], "pad": "q" * 1500}
    return [
        # Untimed rows, as recorded before observation stamps; a result alone in its turn.
        user("u-legacy", "old request"),
        agent(
            "a-legacy",
            "old answer",
            [
                call("t-old", command="make " + "x" * 2000, description="Builds it"),
                answer("t-old", HEAVY),
            ],
        ),
        # Only some parts are timed, and the timed one loses its stamp when it is elided.
        agent("a-mixed", "partly timed", [call("t-mixed"), answer("t-mixed", HEAVY, 3)]),
        # A row repaired from the log.
        agent(
            "a-repaired",
            "one\n\ntwo",
            [text("one"), text("two")],
            metadata={REPAIR_KEY: {"schema": 1, "digest": "d" * 64, "source": "normalized_log"}},
        ),
        # Text that is not valid Unicode, in the body and a part.
        agent(
            "a-broken",
            "half \ud83d and pair \ud83d\ude00",
            [text("lone \udc00"), answer("t-none", HEAVY)],
        ),
        # Hidden and room rows, and a labelled sender.
        agent(
            "a-internal",
            "for the agents only",
            [text("for the agents only")],
            visibility="internal",
            participant_id="peer-1",
            participant_meta={"persona": "reviewer"},
            thread_id="thread-1",
        ),
        user("u-sender", "from a session", sender={"kind": "session", "name": "synthetic"}),
        # A timed turn that a steering message splits, with an image and a heavy result.
        user("u-timed", "do the work", 10),
        agent(
            "a-split",
            "firstsecondthird",
            [
                text("first", 11),
                call("t-1", 12),
                answer("t-1", HEAVY, 13),
                call("t-img", 14, "Read", file_path="/tmp/a.png"),
                answer("t-img", image, 15),
                text("second", 21),
                call("t-2", 22, command="echo " + "y" * 3000),
                answer("t-2", [{"type": "text", "text": HEAVY}], 23),
                text("third", 24),
            ],
            24,
            metadata={"usage": {"output_tokens": 5}, "cost": 0.1, "status": "completed"},
        ),
        user("u-steer", "also this", 20, metadata={"steering_state": "active"}),
        # A present-file card, stored before the turn whose call presented it.
        user("u-card", "show me", 30),
        agent(
            "card",
            "report.pdf",
            [call("file-1", None, "present_file", file_id="file-1", name="report.pdf")],
            32,
            metadata={
                "present_file": True,
                "present_file_names": {"files": ["report.pdf"], "title": None},
                "present_file_anchor": {"tool_use_id": "t-present", "seq": 32},
            },
        ),
        agent(
            "a-presents",
            "beforeafter",
            [
                text("before", 31),
                call("t-present", 32, command="present-file report.pdf"),
                answer("t-present", "ok", 33),
                text("after", 34),
            ],
            34,
            metadata={"usage": {"output_tokens": 7}},
        ),
        # A question, closed without an answer.
        user("u-ask", "ask me", 40),
        agent(
            "a-question",
            "",
            [
                call("t-ask", 41, "AskUserQuestion", **question),
                {
                    "type": "tool_result",
                    "tool_use_id": "t-ask",
                    "content": "Dismissed: closed. No answer was given.",
                    "is_error": True,
                    "metadata": {"source": "skuld_dismissal", "dismissed": True},
                    **stamp(42),
                },
            ],
            42,
        ),
        user("u-failed", "never arrived", 50, metadata={"steering_state": "failed"}),
        agent("a-last", "the end", [text("the end", 51)], 51, metadata={"stop_reason": "end_turn"}),
    ]


def unreadable_result() -> dict:
    """A heavy tool result with half a surrogate pair, which has no UTF-8 form."""
    return agent("a-unreadable", "look", [call("t-u"), answer("t-u", "\ud800" + HEAVY)])


def many_rows(count: int, *, body_bytes: int = 1500) -> list[dict]:
    """A long timed conversation: a message, then an answer with two tool calls."""
    rows: list[dict] = []
    seq = 1
    while len(rows) < count:
        n = len(rows)
        rows.append(user(f"u-{n}", f"request {n}", seq))
        rows.append(
            agent(
                f"a-{n}",
                f"answer {n}",
                [
                    text(f"I look at {n}", seq + 1),
                    call(f"t-{n}-1", seq + 2, command=f"grep {n} notes.txt"),
                    answer(f"t-{n}-1", f"{n} " + "r" * body_bytes, seq + 3),
                    call(f"t-{n}-2", seq + 4, "Read", file_path=f"/tmp/{n}.txt"),
                    answer(f"t-{n}-2", f"{n} short", seq + 5),
                    text(f"answer {n}", seq + 6),
                ],
                seq + 6,
                metadata={"usage": {"output_tokens": 9}, "cost": 0.01},
            )
        )
        seq += 8
    return rows[:count]


def log_entries(turns: list[dict]) -> list[SessionLogEntry]:
    """The durable log of these turns, as the broker writes finished turns."""
    return [
        SessionLogEntry(
            session_id=SESSION_ID,
            seq=100 + index,
            kind="conversation.turn",
            payload={"turn": turn_record(ConversationTurn(**copy.deepcopy(turn)))},
            ts=START + timedelta(seconds=index),
            role=turn["role"],
        )
        for index, turn in enumerate(turns)
    ]


def make_broker(workspace: Path, turns: list[dict]) -> Broker:
    broker = Broker(SkuldSettings(session={"id": str(SESSION_ID), "workspace_dir": str(workspace)}))
    broker._conversation_turns = [ConversationTurn(**copy.deepcopy(turn)) for turn in turns]
    broker._activity_state_since = START.timestamp()
    return broker


def write_open_turn(broker: Broker) -> None:
    """The agent is in the middle of a turn: text, a call and a heavy result so far."""
    broker._pending_assistant_content = "working on it"
    broker._pending_assistant_parts = [
        text("working on it", 61),
        call("t-open", 62),
        answer("t-open", HEAVY, 63),
    ]
    broker._pending_assistant_last_ts = START


class Reads:
    """GETs against Forge, with the calls that reached the broker."""

    def __init__(self, client: httpx.AsyncClient, broker_calls: list[tuple[dict, int]]) -> None:
        self._client = client
        #: ``(params, answer bytes)`` of each read Forge sent to the broker.
        self.broker_calls = broker_calls
        self.archive: SessionArchiveService | None = None

    async def get(self, path: str = "", **params: Any) -> httpx.Response:
        return await self._client.get(
            f"/api/v1/forge/sessions/{SESSION_ID}/conversation{path}", params=params
        )


@asynccontextmanager
async def open_reads(
    broker: Broker | None,
    *,
    durable: list[dict] | None = None,
    entries: list[SessionLogEntry] | None = None,
    router_options: dict | None = None,
    on_broker_request: Callable[[httpx.Request], httpx.Request | httpx.Response] | None = None,
) -> AsyncIterator[Reads]:
    """Forge in front of ``broker``, or of the durable log alone when there is none."""
    session = Session(
        id=SESSION_ID,
        name="synthetic",
        model="test",
        status=SessionStatus.RUNNING if broker else SessionStatus.STOPPED,
        chat_endpoint="ws://broker.test/session" if broker else None,
    )
    repository = InMemorySessionRepository()
    await repository.create(session)
    sessions = SessionService(
        repository=repository, pod_manager=MockPodManager(), validate_repos=False
    )
    archive = SessionArchiveService(
        sessions,
        _NoWorkspaceStorage(),
        _archive_store(),
        event_log_repository=InMemoryEventLog(
            log_entries(durable or []) if entries is None else entries
        ),
    )
    app = FastAPI()
    app.include_router(
        rest.create_router(
            sessions,
            archive_service=archive,
            session_participant_service=make_session_participant_service(sessions),
            durable_transcripts=DurableTranscripts(),
            **(router_options or {}),
        )
    )
    calls: list[tuple[dict, int]] = []
    broker_transport = httpx.ASGITransport(app=broker_api.app)

    async def to_broker(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if on_broker_request is not None:
            changed = on_broker_request(request)
            if isinstance(changed, httpx.Response):
                return changed
            request = changed
        answered = await broker_transport.handle_async_request(request)
        body = await answered.aread()
        calls.append((params, len(body)))
        return httpx.Response(answered.status_code, headers=answered.headers, content=body)

    real_client = httpx.AsyncClient
    rest._DURABLE_COUNT_CACHE.clear()
    with (
        patch.object(broker_api, "_broker_getter", lambda: broker),
        patch.object(
            rest.httpx,
            "AsyncClient",
            lambda **kw: real_client(**kw, transport=httpx.MockTransport(to_broker)),
        ),
    ):
        async with real_client(
            transport=httpx.ASGITransport(app=app), base_url="http://forge.test", timeout=120
        ) as client:
            reads = Reads(client, calls)
            reads.archive = archive
            yield reads
            # The durable count is warmed off the request path; let it end with the test.
            for _ in range(200):
                if not rest._DURABLE_WARMING:
                    break
                await asyncio.sleep(0.01)


async def warmed() -> None:
    """Until the durable rows that a read started to count are counted."""
    for _ in range(200):
        if not rest._DURABLE_WARMING:
            return
        await asyncio.sleep(0.01)


class FailingBroker:
    """A broker that fails the first call of every client read, or all of them."""

    def __init__(self, failure: Exception | httpx.Response, *, once: bool) -> None:
        self._failure = failure
        self._once = once
        self._failed = False

    def next_read(self) -> None:
        self._failed = False

    def __call__(self, request: httpx.Request) -> httpx.Request | httpx.Response:
        if self._once and self._failed:
            return request
        self._failed = True
        if isinstance(self._failure, httpx.Response):
            return self._failure
        raise self._failure


def old_requests(turn_ids: list[str]) -> list[tuple[str, dict]]:
    """Every conversation read a client could send before LEX-3940."""
    windows = [
        {},
        {"limit": 1},
        {"limit": 5},
        {"limit": 5, "before": 3},
        {"limit": 1, "before": 1},
        {"limit": 200},
        {"limit": 5, "before": 5000},
        {"before": 4},
        {"limit": 4, "before": 2, "max_bytes": 1500},
        {"limit": 200, "max_bytes": 6000},
        {"limit": 3, "after_id": "u-legacy"},
        {"after": 3},
        {"after": 3, "limit": 2, "before": 1},
        {"after": 0, "after_id": "u-legacy"},
        {"after": 0, "after_id": "someone-else"},
        {"after": 5000},
        {"tail": 2},
        {"tail": 3, "history_protocol": 2, "limit": 3},
        {"history_protocol": 2},
        {"history_protocol": 2, "limit": 3, "max_bytes": 8192},
        {"history_protocol": 2, "limit": 3, "max_bytes": 5000, "part_paging": 1},
    ]
    requests = [("", {**window, "detail": d}) for d in ("full", "shallow") for window in windows]
    requests += [
        ("", {"detail": "voice", "limit": 4}),
        ("", {"detail": "voice", "limit": 4, "since_turn": "u-ask"}),
        # Refused ones keep their status and words.
        ("", {"tail": 2, "before": 1}),
        ("", {"cursor": "x"}),
        ("", {"history_protocol": 2, "before": 1}),
        ("", {"history_protocol": 2, "cursor": "%%%"}),
        ("", {"limit": -1}),
        ("", {"part_paging": 1}),
    ]
    for turn_id in [*turn_ids, "no-such-turn"]:
        requests += [
            (f"/turns/{turn_id}", {}),
            ("", {"turn_id": turn_id, "detail": "full"}),
            ("", {"turn_id": turn_id, "detail": "shallow"}),
            ("", {"turn_id": turn_id, "detail": "shallow", "limit": 2, "before": 1}),
        ]
    return requests


def comparable(response: httpx.Response) -> dict:
    """An answer without its timings: exact key order, everything else as sent."""
    try:
        body = json.loads(response.content)
    except ValueError:
        body = response.text
    if isinstance(body, dict) and isinstance(body.get("_prep"), dict):
        body["_prep"] = {
            key: ("time" if key.endswith("_ms") else value) for key, value in body["_prep"].items()
        }
    return {"status": response.status_code, "body": json.dumps(body, ensure_ascii=True)}


async def answers(workspace: Path) -> dict[str, dict]:
    """Every old request in every situation, keyed by a readable name."""
    turns = every_kind_of_row()
    fuller = [*turns, user("u-only-durable", "the broker missed this", 70)]
    untimed = [
        user("u-0", "hello"),
        agent("a-0", "partly timed", [call("t-m"), answer("t-m", HEAVY, 3)]),
        user("u-1", "again"),
    ]
    situations: dict[str, tuple[list[dict] | None, list[dict], bool]] = {
        "live": (turns, turns, False),
        "live, writing": (turns, turns, True),
        "live, behind the log": (turns, fuller, False),
        "live, partly timed": (untimed, untimed, False),
        "live, one request": (turns[:1], turns, False),
        "live, one answer": (turns[1:2], [], False),
        "live, empty": ([], turns, False),
        "live, unreadable tool result": ([unreadable_result(), *turns], turns, False),
        "stopped": (None, turns, False),
        "stopped, unreadable tool result": (None, [unreadable_result(), turns[0]], False),
        "stopped, nothing kept": (None, [], False),
    }
    out: dict[str, dict] = {}
    for name, (live, durable, writing) in situations.items():
        broker = make_broker(workspace, live) if live is not None else None
        if broker is not None and writing:
            write_open_turn(broker)
        async with open_reads(broker, durable=durable) as reads:
            rows = (await reads.get()).json().get("turns", [])
            ids = [row["id"] for row in rows] + ["a-split", "a-presents", "u-legacy"]
            # Twice: the second round finds the durable count and the shallow listing warm.
            for round_ in ("cold", "warm"):
                for path, params in old_requests(list(dict.fromkeys(ids))):
                    key = f"{name} | {round_} | {path or '/'} {json.dumps(params)}"
                    out[key] = comparable(await reads.get(path, **params))
                await warmed()
    out.update(await answers_of_failing_brokers(workspace))
    return out


def failing_brokers() -> dict[str, tuple[Exception | httpx.Response, bool]]:
    def unavailable(reason: str) -> httpx.Response:
        return httpx.Response(502, headers={"x-niuu-broker-unavailable": reason}, json={})

    return {
        "slow once": (httpx.ReadTimeout("slow"), True),
        "slow": (httpx.ReadTimeout("slow"), False),
        "gone": (httpx.ConnectError("refused"), False),
        "error once": (httpx.Response(500, json={"detail": "error"}), True),
        "proxy: slow once": (unavailable("timeout"), True),
        "proxy: gone": (unavailable("connect"), False),
    }


async def answers_of_failing_brokers(workspace: Path) -> dict[str, dict]:
    """The log cuts the conversation differently here, so a wrong source shows."""
    turns = every_kind_of_row()
    out: dict[str, dict] = {}
    for name, (failure, once) in failing_brokers().items():
        failing = FailingBroker(failure, once=once)
        async with open_reads(
            make_broker(workspace, turns), durable=turns[2:], on_broker_request=failing
        ) as reads:
            for round_ in ("cold", "warm"):
                for path, params in old_requests(["u-legacy", "u-timed", "a-split", "a-last"]):
                    failing.next_read()
                    key = f"broker {name} | {round_} | {path or '/'} {json.dumps(params)}"
                    out[key] = comparable(await reads.get(path, **params))
                await warmed()
    return out


def main() -> None:
    with tempfile.TemporaryDirectory() as workspace:
        result = asyncio.run(answers(Path(workspace)))
    Path(sys.argv[1]).write_text(json.dumps(result, indent=0, sort_keys=True), encoding="utf-8")
    print(f"{len(result)} answers written")


if __name__ == "__main__":
    main()
