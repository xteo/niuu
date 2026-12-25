"""Which sessions' brokers may keep their built conversation rows (LEX-3940).

A broker is a process of its own and does not know how many others hold a copy. Forge does:
it asks a broker to keep one only while a slot is free, so all sessions together hold at
most ``max_sessions`` times the broker's ``conversation_copy_max_bytes``.

A slot is taken before the request goes out and lives at least as long as the copy it
stands for: the broker drops its copy ``seconds`` after the last read that asked for one,
and the slot starts anew when that read is answered. After a restart Forge knows no slots,
so for the first ``seconds`` the old copies come on top.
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
    until: float
    #: Answers so far that said the broker holds a copy.
    held_answers: int = 0


@dataclass(frozen=True)
class CopyRequest:
    """One read that asks its broker to keep a copy."""

    session_id: str
    seconds: float
    until: float
    held_answers: int
    #: Until when the slot was held before this read; None when this read took it.
    previous: float | None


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
        self._full = False

    def health(self) -> dict[str, int]:
        """For the health answer: the limit, the slots in use and the reads without one."""
        self._expire()
        return {"limit": self._max_sessions, "in_use": len(self._slots), "refused": self._refused}

    def take(self, session_id: str) -> CopyRequest | None:
        """Permission to ask this session's broker for a copy; None when no slot is free."""
        if self._max_sessions <= 0:
            return None  # switched off
        now = self._expire()
        until = now + self._seconds
        slot = self._slots.get(session_id)
        if slot is None:
            if len(self._slots) >= self._max_sessions:
                self._refuse()
                return None
            self._slots[session_id] = slot = _Slot(until)
            previous = None
        else:
            previous, slot.until = slot.until, until
        return CopyRequest(session_id, self._seconds, until, slot.held_answers, previous)

    def answered(self, request: CopyRequest, status_code: int, header: str | None) -> None:
        """The broker (or the proxy before it) answered.

        ``held`` starts the slot's time anew. ``none`` frees it: the conversation is short,
        or an agent is writing. So does a good answer without the header, from a broker that
        is older than this. Any other answer says nothing, so there may be a copy.
        """
        if header == "held":
            slot = self._slots.setdefault(request.session_id, _Slot(0))
            slot.until = self._clock() + self._seconds
            slot.held_answers += 1
            return
        if header is None and status_code != 200:
            self.lost(request)
            return
        slot = self._slots.get(request.session_id)
        # Reads overlap: one that was answered "held" since this one began may be the later.
        if slot is not None and slot.held_answers == request.held_answers:
            del self._slots[request.session_id]

    def lost(self, request: CopyRequest) -> None:
        """No answer, though the broker may have read the request: it may hold a copy."""
        slot = self._slots.setdefault(request.session_id, _Slot(0))
        slot.until = self._clock() + self._seconds

    def unreached(self, request: CopyRequest) -> None:
        """The broker never got the request, so the slot is as it was before."""
        slot = self._slots.get(request.session_id)
        if slot is None or slot.until != request.until:
            return
        if request.previous is None:
            del self._slots[request.session_id]
            return
        slot.until = request.previous

    def _expire(self) -> float:
        now = self._clock()
        self._slots = {sid: slot for sid, slot in self._slots.items() if slot.until > now}
        if len(self._slots) < self._max_sessions:
            self._full = False
        return now

    def _refuse(self) -> None:
        self._refused += 1
        if self._full:
            return
        self._full = True  # one warning each time they run out; /health has the count
        logger.warning(
            "All %d conversation copies are in use (conversation_copy_sessions): the "
            "conversations of further sessions are built for every read",
            self._max_sessions,
        )
