"""Show a present-file card where the agent presented it (LEX-2929).

``present-file`` runs inside one of the agent's tool calls, while the agent's turn is
still open. The broker records the card at once, as its own turn, so the card is live and
durable immediately; the agent's turn is recorded only when it ends. Stored order is
therefore card first, then the whole agent turn, and every reader showed the card above
everything the agent did in that turn.

This read projection moves each card to the point where it was presented: it splits the
agent turn that holds the presenting call into two display rows, the work up to and
including that call (with the call's result and any subagent work under it) and the rest,
and puts the card between them. Like ``conversation_timeline``, it is derived on every
read: the durable log and the stored turns are never rewritten, so live history, a
reload, a rebuild from the log and a broker restart all give the same rows.

The presenting call is found in one of two ways:

* the anchor the broker records when the card is presented (``present_file_anchor``): the
  agent's open tool call at that moment;
* for cards recorded before the anchor existed, the one tool call in the following agent
  turn whose input runs ``present-file`` and names the card's file. Two or more such calls
  is ambiguous, and the card stays where it was stored.

A card presented while no agent turn is open has no anchor and no match, and stays where it
is: after the turn before it.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from niuu.domain.conversation_timeline import TIMELINE_KEY, observation, timeline

PRESENT_FILE_TOOL = "present_file"
PRESENT_FILE_COMMAND = "present-file"
#: Card metadata recorded at present time: ``{"tool_use_id": <open call>, "seq": <log seq>}``.
ANCHOR_KEY = "present_file_anchor"
#: Marks a display row cut from an agent turn around a card. Such rows are final: neither
#: this projection nor ``conversation_timeline`` projects them again.
FRAGMENT_KEY = "present_file_fragment"
#: Marks a card this projection placed (it moved from where it was stored).
PLACEMENT_KEY = "present_file_placement"
_NAMESPACE = uuid.UUID("3f0c7c52-6a8e-4d0b-9f6e-2b9d1c4e7a15")
#: Accounting belongs to the turn's last row, as in ``conversation_timeline``.
_ACCOUNTING_KEYS = (
    "usage",
    "cost",
    "stop_reason",
    "status",
    "is_error",
    "error",
    "messageType",
    "final_output",
)


def is_present_file_turn(turn: object) -> bool:
    """A card turn: the broker's self-contained ``present_file`` assistant turn."""
    if not isinstance(turn, dict) or turn.get("role") != "assistant":
        return False
    metadata = turn.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("present_file") is not True:
        return False
    parts = turn.get("parts")
    return isinstance(parts, list) and any(_is_card_part(part) for part in parts)


def is_presented_fragment(turn: object) -> bool:
    """A display row this projection cut from an agent turn."""
    metadata = turn.get("metadata") if isinstance(turn, dict) else None
    return isinstance(metadata, dict) and isinstance(metadata.get(FRAGMENT_KEY), dict)


def has_presented_placement(turns: list) -> bool:
    """Whether any row was produced by this projection (it changes positional order)."""
    for turn in turns:
        metadata = turn.get("metadata") if isinstance(turn, dict) else None
        if isinstance(metadata, dict) and (
            isinstance(metadata.get(FRAGMENT_KEY), dict)
            or isinstance(metadata.get(PLACEMENT_KEY), dict)
        ):
            return True
    return False


def presenting_call_anchor(parts: list[dict], *, seq: int | None) -> dict | None:
    """The anchor for a card presented now, given the open agent turn's parts.

    The presenting call is the agent's latest tool call that has no result yet, preferring
    one whose input runs ``present-file``. ``None`` when the turn holds no open call.
    """
    answered = {
        part.get("tool_use_id")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "tool_result"
    }
    open_calls = [
        part
        for part in parts
        if isinstance(part, dict)
        and part.get("type") == "tool_use"
        and isinstance(part.get("id"), str)
        and part["id"]
        and part["id"] not in answered
        and part.get("name") != PRESENT_FILE_TOOL
    ]
    if not open_calls:
        return None
    presenting = [part for part in open_calls if PRESENT_FILE_COMMAND in _input_text(part)]
    anchor: dict[str, Any] = {"tool_use_id": (presenting or open_calls)[-1]["id"]}
    if seq is not None and seq > 0:
        anchor["seq"] = seq
    return anchor


def place_presented_files(turns: list[dict], session_id: str) -> list[dict]:
    """Move each card to where it was presented, splitting the agent turn around it.

    Idempotent: a placed card's presenting call is in a row before it, and a card is only
    ever moved forward, so a second pass changes nothing.
    """
    if not any(is_present_file_turn(turn) for turn in turns):
        return turns
    result = list(turns)
    cards = [index for index, turn in enumerate(result) if is_present_file_turn(turn)]
    # Last card first: placing a card only changes rows at and after its own index, and two
    # cards anchored on the same call keep the order they were presented in.
    for index in reversed(cards):
        card = result[index]
        target = _find_target(result, index, card)
        if target is None:
            continue
        row_index, call_id = target
        rows = _split(result[row_index], call_id, card, session_id)
        result = [*result[:index], *result[index + 1 : row_index], *rows, *result[row_index + 1 :]]
    return result


# --------------------------------------------------------------------------- internals


def _is_card_part(part: object) -> bool:
    return (
        isinstance(part, dict)
        and part.get("type") == "tool_use"
        and part.get("name") == PRESENT_FILE_TOOL
    )


def _input_text(part: dict) -> str:
    value = part.get("input")
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def _card_name(card: dict) -> str:
    for part in card.get("parts") or []:
        if _is_card_part(part) and isinstance(part.get("input"), dict):
            return str(part["input"].get("name") or "")
    return ""


def _find_target(turns: list[dict], index: int, card: dict) -> tuple[int, str] | None:
    """The agent row after the card holding its presenting call, and that call's id."""
    metadata = card.get("metadata") if isinstance(card.get("metadata"), dict) else {}
    anchor = metadata.get(ANCHOR_KEY)
    anchor_id = anchor.get("tool_use_id") if isinstance(anchor, dict) else None
    if isinstance(anchor_id, str) and anchor_id:
        # A recorded call id is unique in the session: look through every later row.
        for row_index in range(index + 1, len(turns)):
            row = turns[row_index]
            if _is_agent_row(row) and _has_call(row, anchor_id):
                return row_index, anchor_id
        return None
    return _legacy_target(turns, index, card)


def _legacy_target(turns: list[dict], index: int, card: dict) -> tuple[int, str] | None:
    """A card stored without an anchor: its one ``present-file`` call naming the file,
    in the agent rows before the next human turn."""
    name = _card_name(card)
    if not name:
        return None
    # Names are matched as they appear inside the JSON-encoded input (quotes escaped).
    needle = json.dumps(name, ensure_ascii=False)[1:-1]
    matches: list[tuple[int, str]] = []
    for row_index in range(index + 1, len(turns)):
        row = turns[row_index]
        if not isinstance(row, dict) or row.get("role") == "user":
            break
        if not _is_agent_row(row):
            continue
        for part in row.get("parts") or []:
            if not (
                isinstance(part, dict)
                and part.get("type") == "tool_use"
                and isinstance(part.get("id"), str)
                and part["id"]
                and part.get("name") != PRESENT_FILE_TOOL
            ):
                continue
            text = _input_text(part)
            if PRESENT_FILE_COMMAND in text and needle in text:
                matches.append((row_index, part["id"]))
    return matches[0] if len(matches) == 1 else None


def _is_agent_row(row: object) -> bool:
    return (
        isinstance(row, dict)
        and row.get("role") == "assistant"
        and not is_present_file_turn(row)
        and isinstance(row.get("parts"), list)
    )


def _has_call(row: dict, call_id: str) -> bool:
    return any(
        isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id") == call_id
        for part in row["parts"]
    )


def _root_call(parts: list[dict], call_id: str) -> str:
    """A call made inside a subagent belongs to the subagent's own call in this row."""
    parents = {
        part["id"]: part.get("parent_tool_use_id")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id")
    }
    current = call_id
    seen = {current}
    while isinstance(parents.get(current), str) and parents[current] in parents:
        current = parents[current]
        if current in seen:
            break
        seen.add(current)
    return current


def _split(row: dict, call_id: str, card: dict, session_id: str) -> list[dict]:
    """``[before, card, after]``; ``[row, card]`` when nothing follows in a finished row."""
    parts = [part for part in row["parts"] if isinstance(part, dict)]
    root = _root_call(parts, call_id)
    cut = next(
        index
        for index, part in enumerate(parts)
        if part.get("type") == "tool_use" and part.get("id") == root
    )
    calls = {
        part["id"]
        for part in parts[: cut + 1]
        if part.get("type") == "tool_use" and isinstance(part.get("id"), str)
    }
    before: list[dict] = []
    after: list[dict] = []
    for index, part in enumerate(parts):
        if index <= cut:
            before.append(part)
            continue
        # A result stays with its call, and a subagent's work with the subagent's call.
        if (part.get("type") == "tool_result" and part.get("tool_use_id") in calls) or (
            part.get("parent_tool_use_id") in calls
        ):
            before.append(part)
            if part.get("type") == "tool_use" and isinstance(part.get("id"), str):
                calls.add(part["id"])
            continue
        after.append(part)

    in_progress = row.get("in_progress") is True
    placed_card = _placed(card, row)
    if not after and not in_progress:
        return [row, placed_card]

    card_id = str(card.get("id") or "")
    source_metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    source_stamp = timeline(source_metadata) or {}
    source_turn_id = source_stamp.get("source_turn_id", row.get("id"))
    anchor = (card.get("metadata") or {}).get(ANCHOR_KEY)
    anchor_seq = anchor.get("seq") if isinstance(anchor, dict) else None
    # The live (open) turn is stamped so a client reconciling its live view against these
    # rows matches items across them; finished rows keep the stamps their parts carry.
    fallback = (
        observation(anchor_seq, str(card.get("created_at") or ""))
        if in_progress and type(anchor_seq) is int and anchor_seq > 0
        else None
    )

    first_meta = {k: v for k, v in source_metadata.items() if k not in _ACCOUNTING_KEYS}
    first_meta[FRAGMENT_KEY] = {"card_id": card_id, "source_turn_id": row.get("id")}
    first_stamp = _fragment_stamp(before, fallback)
    _set_stamp(first_meta, first_stamp, source_turn_id, terminal=False)
    first = {
        **row,
        "id": str(uuid.uuid5(_NAMESPACE, f"{session_id}:{card_id}:before")),
        "parts": before,
        "content": _joined_text(before),
        # The work before the card happened before it was presented.
        "created_at": card.get("created_at") or row.get("created_at"),
        "metadata": first_meta,
    }
    first.pop("in_progress", None)

    rest_meta = dict(source_metadata)
    rest_meta[FRAGMENT_KEY] = {"card_id": card_id, "source_turn_id": row.get("id")}
    _set_stamp(
        rest_meta,
        _fragment_stamp(after, fallback),
        source_turn_id,
        terminal=source_stamp.get("source_turn_terminal", True),
    )
    rest_text = _joined_text(after)
    if not rest_text and not _has_text_part(parts):
        # Prose kept only as the turn's content (legacy rows) stays on its last row.
        rest_text = str(row.get("content") or "")
    rest = {**row, "parts": after, "content": rest_text, "metadata": rest_meta}
    return [first, placed_card, rest]


def _placed(card: dict, row: dict) -> dict:
    metadata = dict(card.get("metadata") or {})
    metadata[PLACEMENT_KEY] = {"source_turn_id": row.get("id")}
    return {**card, "metadata": metadata}


def _fragment_stamp(parts: list[dict], fallback: dict | None) -> dict | None:
    stamps = [stamp for part in parts if (stamp := timeline(part)) is not None]
    if stamps:
        return dict(min(stamps, key=lambda stamp: stamp["seq"]))
    if fallback is None or timeline({TIMELINE_KEY: fallback}) is None:
        return None
    return {**fallback, "span_seq": fallback["seq"]}


def _set_stamp(metadata: dict, stamp: dict | None, source_turn_id: Any, *, terminal: bool) -> None:
    if stamp is None:
        metadata.pop(TIMELINE_KEY, None)
        return
    metadata[TIMELINE_KEY] = {
        **stamp,
        "fragment": True,
        "source_turn_id": source_turn_id,
        "source_turn_terminal": bool(terminal),
    }


def _has_text_part(parts: list[dict]) -> bool:
    return any(part.get("type") == "text" and part.get("text") for part in parts)


def _joined_text(parts: list[dict]) -> str:
    """The turn content rule of ``transcript_reducer._sync_text_content``."""
    text = ""
    previous: dict | None = None
    for part in parts:
        value = part.get("text")
        if part.get("type") != "text" or not isinstance(value, str) or not value:
            continue
        if previous is not None:
            text += "\n\n" if previous.get("id") or part.get("id") else "\n"
        text += value
        previous = part
    return text
