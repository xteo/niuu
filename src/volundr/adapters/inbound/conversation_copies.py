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

from skuld.conversation_read import COPY_HEADER

logger = logging.getLogger(__name__)

DEFAULT_COPY_SESSIONS = 16
DEFAULT_COPY_SECONDS = 300.0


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
        self._until: dict[str, float] = {}
        self._refused = 0

    def take(self, session_id: str) -> float:
        """Seconds the broker may keep its copy; 0 when every slot is taken."""
        now = self._clock()
        self._until = {sid: until for sid, until in self._until.items() if until > now}
        if session_id not in self._until and len(self._until) >= self._max_sessions:
            self._refused += 1
            logger.info(
                "All %d conversation copies are in use (conversation_copy_sessions); this "
                "session's conversation is built for every read. Refused %d times so far",
                self._max_sessions,
                self._refused,
            )
            return 0
        self._until[session_id] = now + self._seconds
        return self._seconds

    def answered(self, session_id: str, status_code: int | None, header: str | None) -> None:
        """What became of a request that asked for a copy.

        A good answer that does not say ``held`` means there is none: the conversation is
        short, or an agent is writing, or the broker is older than this. After an error or
        no answer at all there may be one, so the slot stays.
        """
        if status_code == 200 and header != "held":
            self._until.pop(session_id, None)
            return
        self._until[session_id] = self._clock() + self._seconds


__all__ = ["COPY_HEADER", "DEFAULT_COPY_SECONDS", "DEFAULT_COPY_SESSIONS", "ConversationCopySlots"]
