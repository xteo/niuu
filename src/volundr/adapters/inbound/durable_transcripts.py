"""Durable transcript rebuilds: at most one per session at a time, shallow results remembered.

A session without a reachable pod (stopped, or its pod down) is served from the durable
rebuild (``ForgeService.get_transcript``): every event of the session's log is read and
folded into turns. On a big session that is hundreds of MB of Python objects (43k events,
136 MB of log rows on Valhalla), and a client polls the conversation every few seconds,
often several requests at once. Each poll rebuilt from scratch, the rebuilds overlapped,
and the API was OOMKilled.

Two rules keep that bounded:

* **Single flight.** Rebuilds of one session run one at a time; a request that arrives
  while one runs waits for it (and, for shallow reads, is then served from the cache).
* **Shallow cache.** The shallow (tool_result-elided) rebuild is kept per session, keyed on
  the event log's ``MAX(seq)``. A stopped session's log does not grow, so every later
  shallow read is free; a new event invalidates the entry. Only the elided form is kept,
  never the full one, and only for the most recently used sessions. A session without an
  event log (seq 0: archive or workspace transcript) is never cached, as nothing says when
  it changed.

Full reads (tool-result lookups, the transcript download, ``detail=full``) are single-flight
but not cached: their payload is the heavy one.

One message in full (``item``, LEX-3940) needs no rebuild once the shallow transcript is
kept. Only its elided tool bodies are missing there; they are read from the log rows that
hold them, and used only when each one has the digest taken when it was elided. Anything
else (a body that is not found, or not the same) rebuilds as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from niuu.domain.conversation_timeline import resolve_timeline_turn
from niuu.domain.text_projection import projection_revision
from skuld.conversation_shallow import elide_turns

logger = logging.getLogger(__name__)

#: Sessions whose shallow transcript is kept. Elided transcripts are small, but a few
#: thousand turns of text still add up; this bounds the worst case.
DEFAULT_MAX_SESSIONS = 16


class _TranscriptSource(Protocol):
    async def get_transcript(self, session_id: UUID) -> dict:
        """The full durable transcript (``ForgeService.get_transcript``)."""

    async def durable_latest_seq(self, session_id: UUID) -> int:
        """The event log's ``MAX(seq)``, 0 without one."""

    async def get_tool_bodies(self, session_id: UUID, refs: list[ToolRef]) -> dict[ToolRef, Any]:
        """The tool bodies the last rebuild met, read from their log rows."""


#: A tool body: ``("tool_use", call id)`` is its input, ``("tool_result", call id)`` its content.
ToolRef = tuple[str, str]
_BODY_KEYS = {"tool_use": ("id", "input"), "tool_result": ("tool_use_id", "content")}


@dataclass(frozen=True)
class _ElidedPart:
    """What the shallow row lacks of one part: where, the part without its body, its digest."""

    index: int
    ref: ToolRef
    light: dict[str, Any]
    digest: bytes

    def restored(self, body: Any) -> dict[str, Any] | None:
        if _digest(body) != self.digest:
            return None
        return {**self.light, _BODY_KEYS[self.ref[0]][1]: body}


@dataclass(frozen=True)
class _Kept:
    """A session's shallow transcript at one log seq."""

    seq: int
    payload: dict[str, Any]
    #: Of the FULL rows: an elided row can lose the stamp the revision looks at.
    revision: str
    #: Row index -> its elided parts. A row without an entry is complete as kept.
    elided: dict[int, list[_ElidedPart]]


@dataclass(frozen=True)
class DurableItem:
    """One message of a durable transcript and the listing it sits in."""

    turn: dict[str, Any] | None
    revision: str
    #: Every row of the transcript; tool bodies may be elided.
    listing: list


class DurableTranscripts:
    """Single-flight durable rebuilds, with the shallow result cached per (session, seq)."""

    def __init__(self, max_sessions: int = DEFAULT_MAX_SESSIONS) -> None:
        self._max_sessions = max_sessions
        self._shallow: OrderedDict[str, _Kept] = OrderedDict()
        # One lock per session, alive only while someone holds or waits on it.
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

    def _lock(self, sid: str) -> asyncio.Lock:
        lock = self._locks.get(sid)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[sid] = lock
        return lock

    async def full(self, source: _TranscriptSource, session_id: UUID) -> dict:
        """The full durable transcript, rebuilt under the session's lock."""
        async with self._lock(str(session_id)):
            return await source.get_transcript(session_id)

    async def shallow(self, source: _TranscriptSource, session_id: UUID) -> dict:
        """The tool_result-elided durable transcript, rebuilt only when the event log grew."""
        async with self._lock(str(session_id)):
            seq = await source.durable_latest_seq(session_id)
            kept = self._hit(session_id, seq)
            if kept is not None:
                return kept.payload
            return self._keep(session_id, seq, await source.get_transcript(session_id))

    async def item(
        self, source: _TranscriptSource, session_id: UUID, turn_id: str, *, shallow: bool
    ) -> DurableItem:
        """One message, in full unless ``shallow``; ``turn`` is ``None`` when it is unknown."""
        async with self._lock(str(session_id)):
            seq = await source.durable_latest_seq(session_id)
            kept = self._hit(session_id, seq)
            if kept is not None:
                rows = kept.payload["turns"]
                row = resolve_timeline_turn(rows, turn_id)
                if row is None:
                    # An archive written since then may hold a row that the log does not.
                    return await self._rebuilt_item(source, session_id, seq, turn_id)
                if not shallow:
                    row = await self._in_full(source, session_id, kept, row)
                    if row is None:
                        logger.info("Message of session %s is rebuilt with its log", session_id)
                        row = resolve_timeline_turn(
                            _rows(await source.get_transcript(session_id)), turn_id
                        )
                return DurableItem(row, kept.revision, rows)
            return await self._rebuilt_item(source, session_id, seq, turn_id)

    async def _rebuilt_item(
        self, source: _TranscriptSource, session_id: UUID, seq: int, turn_id: str
    ) -> DurableItem:
        """The message from a full rebuild, whose shallow form is kept."""
        payload = await source.get_transcript(session_id)
        self._keep(session_id, seq, payload)
        rows = _rows(payload)
        return DurableItem(resolve_timeline_turn(rows, turn_id), _revision(payload), rows)

    @staticmethod
    async def _in_full(
        source: _TranscriptSource, session_id: UUID, kept: _Kept, row: dict
    ) -> dict | None:
        """The kept row with its elided bodies read back, or ``None``."""
        index = next(i for i, candidate in enumerate(kept.payload["turns"]) if candidate is row)
        elided = kept.elided.get(index)
        if not elided:
            return row
        bodies = await source.get_tool_bodies(session_id, [part.ref for part in elided])
        parts = list(row["parts"])
        for part in elided:
            restored = part.restored(bodies[part.ref]) if part.ref in bodies else None
            if restored is None:
                return None
            parts[part.index] = restored
        return {**row, "parts": parts}

    def _hit(self, session_id: UUID, seq: int) -> _Kept | None:
        sid = str(session_id)
        kept = self._shallow.get(sid)
        if kept is None or seq <= 0 or kept.seq != seq:
            return None
        self._shallow.move_to_end(sid)
        return kept

    def _keep(self, session_id: UUID, seq: int, payload: dict) -> dict:
        """Elide the transcript and remember it for ``seq``; returns the elided one."""
        sid = str(session_id)
        if not isinstance(payload, dict) or not isinstance(payload.get("turns"), list):
            self._shallow.pop(sid, None)
            return payload
        elided = {**payload, "turns": elide_turns(payload["turns"])}
        if seq <= 0:
            self._shallow.pop(sid, None)
            return elided
        self._shallow[sid] = _Kept(
            seq=seq,
            payload=elided,
            revision=_revision(payload),
            elided=_elided_parts(payload["turns"], elided["turns"]),
        )
        self._shallow.move_to_end(sid)
        while len(self._shallow) > self._max_sessions:
            self._shallow.popitem(last=False)
        return elided

    def clear(self) -> None:
        self._shallow.clear()


def _rows(payload: dict) -> list:
    rows = payload.get("turns") if isinstance(payload, dict) else None
    return rows if isinstance(rows, list) else []


def _revision(payload: dict) -> str:
    return payload.get("projection_revision") or projection_revision(_rows(payload))


def _digest(body: Any) -> bytes:
    """Of the exact JSON: key order counts, as it does in the answer."""
    return hashlib.blake2b(json.dumps(body).encode("ascii"), digest_size=16).digest()


def _elided_parts(full: list, shallow: list) -> dict[int, list[_ElidedPart]]:
    out: dict[int, list[_ElidedPart]] = {}
    for row_index, (turn, short) in enumerate(zip(full, shallow, strict=True)):
        if short is turn:  # not a turn with parts
            continue
        for index, (part, kept) in enumerate(zip(turn["parts"], short["parts"], strict=True)):
            if kept is part:
                continue
            id_key, body_key = _BODY_KEYS[part["type"]]
            out.setdefault(row_index, []).append(
                _ElidedPart(
                    index=index,
                    ref=(part["type"], str(part.get(id_key) or "")),
                    light={**part, body_key: None},
                    digest=_digest(part[body_key]),
                )
            )
    return out
