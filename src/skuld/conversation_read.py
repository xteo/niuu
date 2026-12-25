"""Read-only conversation references shared by HTTP and WebSocket snapshots."""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass
from functools import wraps

from niuu.domain.conversation_timeline import TIMELINE_KEY, project_timeline
from niuu.domain.text_projection import projection_revision

logger = logging.getLogger(__name__)

COPY_HEADER = "X-Skuld-Conversation-Copy"
"""Says whether this broker holds a copy after a read: ``held`` or ``none``."""


def history_write(method):
    """Observe in-flight mutations without serializing or delaying agent/input work.

    CLI events currently broadcast before reducing, with I/O awaits between.
    Snapshot readers must not claim that partially applied event is a boundary.
    Only readers wait; writers retain their original concurrency/delivery flow.
    """

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        self._history_writes_in_flight = getattr(self, "_history_writes_in_flight", 0) + 1
        if not hasattr(self, "_history_quiet"):
            self._history_quiet = asyncio.Event()
        self._history_quiet.clear()
        try:
            return await method(self, *args, **kwargs)
        finally:
            self._history_writes_in_flight -= 1
            if not self._history_writes_in_flight:
                self._history_quiet.set()

    return wrapped


async def wait_history_quiet(broker: object) -> None:
    """Return at a synchronous snapshot boundary, or fail for bounded recovery."""
    async with asyncio.timeout(broker._settings.history_read_timeout_seconds):
        while getattr(broker, "_history_writes_in_flight", 0):
            await broker._history_quiet.wait()


def conversation_rows(broker: object, *, omit_empty_participants: bool = False) -> list[dict]:
    # Do not asdict/deep-copy every historical tool result to serve fifteen rows.
    turns = [vars(turn).copy() for turn in broker._conversation_turns]
    for turn in turns:
        # An unlabelled turn has no sender key, as its rebuild from the log has none.
        if turn["sender"] is None:
            del turn["sender"]
    for turn in turns if omit_empty_participants else []:
        for key in ("participant_id", "participant_meta", "thread_id"):
            if turn.get(key) is None:
                turn.pop(key, None)
    active = broker._serialize_in_progress_turn()
    if active is not None:
        turns.append(active)
    return project_timeline(turns, broker.session_id)


@dataclass(frozen=True)
class ConversationProjection:
    """The rows every history read starts from, with their revision. Never modify them."""

    rows: list[dict]
    revision: str


class ProjectionCopy:
    """The broker's last projection, kept until the conversation changes (LEX-3940).

    Building the rows of a long conversation takes far longer than any read of them. The
    copy shares every text, part and tool body with the conversation itself, so it costs
    the row objects only, and it is valid only for the conversation it was built from:

    * Whatever changes a finished turn or the list of turns calls :meth:`drop` in the same
      step. The list and its length are compared as well.
    * It is neither made nor used while a turn is in progress. That turn's text and parts
      change with every event of the agent.

    A copy is made only for a read that asks for one, and is dropped ``keep_seconds`` after
    the last such read. Forge asks, and limits how many sessions hold one at the same time.
    """

    def __init__(self, *, min_turns: int, max_bytes: int, max_seconds: float) -> None:
        self._min_turns = min_turns
        self._max_bytes = max_bytes
        self._max_seconds = max_seconds
        self._turns: list | None = None
        self._length = 0
        self._projection: ConversationProjection | None = None
        self._bytes = 0
        self._expiry: asyncio.TimerHandle | None = None
        self._counts = {"built": 0, "used": 0, "too_large": 0, "shortened": 0}

    @property
    def held(self) -> bool:
        return self._projection is not None

    def counts(self) -> dict[str, int]:
        """For the health answer: copies made, used, refused or shortened, and bytes held."""
        return {**self._counts, "held_bytes": self._bytes}

    def drop(self) -> None:
        """The conversation changed, or nobody reads it any more."""
        self._projection = None
        self._turns = None
        self._bytes = 0
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def read(self, broker: object, *, keep_seconds: float) -> ConversationProjection:
        """The current projection. No await in here, so nothing changes in between."""
        if keep_seconds > self._max_seconds:
            if not self._counts["shortened"]:  # once; /health has the count
                logger.warning(
                    "Reads ask to keep the conversation rows %s s; "
                    "conversation_copy_max_seconds=%s",
                    keep_seconds,
                    self._max_seconds,
                )
            self._counts["shortened"] += 1
            keep_seconds = self._max_seconds
        turns = broker._conversation_turns
        if broker._serialize_in_progress_turn() is not None:
            self.drop()
            return _build(broker)
        projection = self._projection
        if projection is None or self._turns is not turns or self._length != len(turns):
            self.drop()
            projection = _build(broker)
            if keep_seconds > 0 and len(turns) >= self._min_turns:
                self._hold(turns, projection)
        else:
            self._counts["used"] += 1
        if self.held and keep_seconds > 0:
            if self._expiry is not None:
                self._expiry.cancel()
            self._expiry = asyncio.get_running_loop().call_later(keep_seconds, self.drop)
        return projection

    def _hold(self, turns: list, projection: ConversationProjection) -> None:
        size = _own_bytes(turns, projection.rows)
        if size > self._max_bytes:
            self._counts["too_large"] += 1
            logger.warning(
                "Conversation of %d turns is built anew for every read: a copy needs %d bytes, "
                "more than conversation_copy_max_bytes=%d",
                len(turns),
                size,
                self._max_bytes,
            )
            return
        self._turns, self._length = turns, len(turns)
        self._projection, self._bytes = projection, size
        self._counts["built"] += 1


def _build(broker: object) -> ConversationProjection:
    rows = conversation_rows(broker, omit_empty_participants=True)
    return ConversationProjection(rows=rows, revision=projection_revision(rows))


def _own_bytes(turns: list, rows: list[dict]) -> int:
    """Memory of the rows beyond what the conversation holds anyway."""
    shared = {id(value) for turn in turns for value in (turn.content, turn.parts, turn.metadata)}
    size = sys.getsizeof(rows)
    for row in rows:
        size += sys.getsizeof(row)
        for key in ("content", "parts", "metadata"):
            value = row.get(key)
            if value is not None and id(value) not in shared:
                size += sys.getsizeof(value)
        metadata = row.get("metadata")
        if isinstance(metadata, dict) and id(metadata) not in shared:
            size += sys.getsizeof(metadata.get(TIMELINE_KEY)) + sys.getsizeof(row.get("id"))
    return size
