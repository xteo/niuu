"""Facts about a COMPLETE conversation listing, for answers that carry only part of it.

A read that returns one message or a small window still depends on the whole listing: where
the message sits, and whether the broker's listing is the one to serve at all (an empty or
seed-only one, or one behind the durable log, is not). The broker states these facts beside
such a partial answer under ``LISTING_KEY``, and Forge states them itself for a complete
one, so both come from the one function below. The key is internal: Forge always takes it
out before it answers a client.
"""

from __future__ import annotations

from typing import Any

LISTING_KEY = "_listing"
"""Broker answer field with :func:`listing_facts` (and the message's or window's place)."""


def _in_progress(turn: dict) -> bool:
    if turn.get("in_progress") is True:
        return True
    metadata = turn.get("metadata")
    return isinstance(metadata, dict) and metadata.get("status") == "in_progress"


def settled_tail_id(turns: object) -> str | None:
    """Id of the last turn that is NOT an in-progress row (the comparable transcript tail)."""
    if not isinstance(turns, list):
        return None
    for turn in reversed(turns):
        if not isinstance(turn, dict) or _in_progress(turn):
            continue
        return str(turn.get("id") or "").strip() or None
    return None


def listing_facts(turns: list) -> dict[str, Any]:
    """What decides whether, and where, a listing is served."""
    last = turns[-1] if turns else None
    return {
        "total_turns": len(turns),
        "has_assistant": any(
            isinstance(turn, dict) and turn.get("role") == "assistant" for turn in turns
        ),
        # The LAST row only: a finished row after an open one ends the open span.
        "last_in_progress": isinstance(last, dict) and _in_progress(last),
        "settled_tail_id": settled_tail_id(turns),
    }


def window_bounds(total: int, *, limit: int, before: int) -> tuple[int, int]:
    """``[start, end)`` of the last ``limit`` rows after skipping ``before`` from the end."""
    end = max(0, total - before)
    return max(0, end - limit), end


def turn_position(turns: list, turn_id: object) -> int | None:
    """Index of the first row with this id in a complete listing, or ``None``."""
    return next(
        (i for i, turn in enumerate(turns) if isinstance(turn, dict) and turn.get("id") == turn_id),
        None,
    )
