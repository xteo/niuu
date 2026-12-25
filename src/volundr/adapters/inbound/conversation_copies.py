"""Which sessions' brokers may keep their built conversation rows (LEX-3940).

A broker is a process of its own and does not know how many others hold a copy. Forge does:
it asks a broker to keep one only while a slot is free, so all sessions together hold at
most ``max_sessions`` times the broker's ``conversation_copy_max_bytes``.

A slot is in use while a read that asks for a copy is under way, and as long as there may
be a copy: the broker drops it ``seconds`` after the last read that asked for one, and that
time starts here when the read is answered, so never earlier. After a restart Forge knows
no slots, so for the first ``seconds`` the old copies come on top.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DEFAULT_COPY_SESSIONS = 16
DEFAULT_COPY_SECONDS = 300.0


@dataclass
class _Slot:
    #: Reads under way that asked for a copy.
    reads: int = 0
    #: Until when the broker may hold a copy.
    copy_until: float = 0.0
    #: How often a read ended with a copy that exists or may exist.
    copies_reported: int = 0

    def in_use(self, now: float) -> bool:
        return self.reads > 0 or self.copy_until > now


@dataclass(frozen=True)
class CopyRequest:
    """One read that asks its broker to keep a copy. It ends with ``answered``, ``lost`` or
    ``unreached``, exactly once."""

    session_id: str
    seconds: float
    copies_reported: int


class ConversationCopySlots:
    """The sessions whose broker holds, or is just being asked for, a copy."""

    def __init__(
        self,
        max_sessions: int = DEFAULT_COPY_SESSIONS,
        seconds: float = DEFAULT_COPY_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_sessions = max_sessions
        self._seconds = seconds
        self._clock = clock
        self._slots: dict[str, _Slot] = {}
        self._refused = 0
        self._next_warning = 0.0

    def health(self) -> dict[str, int]:
        """For the health answer: the limit, the slots in use and the reads without one."""
        self._expire()
        return {"limit": self._max_sessions, "in_use": len(self._slots), "refused": self._refused}

    def take(self, session_id: str) -> CopyRequest | None:
        """Permission to ask this session's broker for a copy; None when no slot is free."""
        if self._max_sessions <= 0:
            return None  # switched off
        now = self._expire()
        slot = self._slots.get(session_id)
        if slot is None:
            if len(self._slots) >= self._max_sessions:
                self._refuse(now)
                return None
            self._slots[session_id] = slot = _Slot()
        slot.reads += 1
        return CopyRequest(session_id, self._seconds, slot.copies_reported)

    def answered(self, request: CopyRequest, status_code: int, header: str | None) -> None:
        """The broker (or the proxy before it) answered.

        ``none`` means there is no copy: the conversation is short, or an agent is writing.
        So does an answer without the header, a good one or "not found": it comes from a
        broker that is older than this, or from the proxy. An error says nothing.
        """
        if header is None and status_code not in (200, 404):
            self.lost(request)
            return
        slot = self._slots[request.session_id]
        if header == "held":
            slot.copies_reported += 1
            slot.copy_until = self._clock() + self._seconds
        elif slot.copies_reported == request.copies_reported:
            # Reads overlap: one that ended with a copy, or without an answer, since this one
            # began may be the later one.
            slot.copy_until = 0.0
        self._end(slot)

    def lost(self, request: CopyRequest) -> None:
        """No answer, though the broker may have read the request: it may hold a copy."""
        slot = self._slots[request.session_id]
        slot.copies_reported += 1
        slot.copy_until = self._clock() + self._seconds
        self._end(slot)

    def unreached(self, request: CopyRequest) -> None:
        """The broker never got the request, so whether it holds a copy is as before."""
        self._end(self._slots[request.session_id])

    def _end(self, slot: _Slot) -> None:
        slot.reads -= 1
        self._expire()

    def _expire(self) -> float:
        now = self._clock()
        self._slots = {sid: slot for sid, slot in self._slots.items() if slot.in_use(now)}
        return now

    def _refuse(self, now: float) -> None:
        self._refused += 1
        if now < self._next_warning:
            return  # /health has the count
        self._next_warning = now + self._seconds
        logger.warning(
            "All %d conversation copies are in use (conversation_copy_sessions): the "
            "conversations of further sessions are built for every read",
            self._max_sessions,
        )
