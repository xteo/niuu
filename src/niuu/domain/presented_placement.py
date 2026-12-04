"""Show a present-file card where the agent presented it (LEX-2929).

``present-file`` runs inside one of the agent's tool calls, while the agent's turn is
still open. The broker records the card at once, as its own turn, so the card is live and
durable immediately; the agent's turn is recorded only when it ends. Stored order is
therefore card first, then the whole agent turn, and every reader showed the card above
everything the agent did in that turn.

This read projection moves each card to the point where it was presented. The agent turn
that holds the presenting call is served as rows around the card:

* ``before``: the work up to and including the presenting call, with that call's result
  and any subagent work under it. Its id comes from the call (``<session>:<call>:before``),
  so it is the same while the turn runs and after it ends, and every card presented by
  that call shares it.
* the card(s) presented by that call, in the order they were stored;
* ``rest``: everything after. It keeps the turn's id, its usage/cost/status and its
  ``in_progress`` flag, and may be empty.

Like ``conversation_timeline``, this is derived on every read: the durable log and the
stored turns are never rewritten, so live history, a reload, a rebuild from the log and a
broker restart all give the same rows. A placed card is final: a later read never moves
it again.

The presenting call is found in one of two ways:

* the anchor the broker records when the card is presented (``present_file_anchor``): the
  one open tool call that ran ``present-file`` for this file, or else the only open call;
* otherwise (an older card, or several open calls), the one tool call in the following
  agent turns, up to the next human turn, whose input runs ``present-file`` and names the
  card's file exactly (as a path operand, or as ``--title``). No match, or more than one,
  leaves the card where it was stored.
"""

from __future__ import annotations

import re
import uuid
from bisect import bisect_right
from typing import Any

from niuu.domain.conversation_timeline import TIMELINE_KEY, observation, timeline

PRESENT_FILE_TOOL = "present_file"
PRESENT_FILE_COMMAND = "present-file"
#: Card metadata recorded at present time: ``{"tool_use_id": <call>, "seq": <log seq>}``.
ANCHOR_KEY = "present_file_anchor"
#: Card metadata recorded at present time: ``{"files": [basenames], "title": str | None}``.
NAMES_KEY = "present_file_names"
#: Marks a display row cut from an agent turn around cards. Such rows are final: neither
#: this projection nor ``conversation_timeline`` projects them again.
FRAGMENT_KEY = "present_file_fragment"
#: Marks a card this projection placed. A placed card is never matched again.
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
#: A file name is a whole path operand or path component: after the start, ``/``, a space
#: or a quote; before the end, a space, a quote or a shell delimiter.
_NAME_BEFORE = r"(?:^|(?<=[\s/'\"]))"
_NAME_AFTER = r"(?=$|[\s'\";&|)<>])"
_OPERAND_SPLIT = re.compile(r"[\s'\";&|)<>]+")
_TITLE = re.compile(r"--title(?:=|\s+)(?:(['\"])(.*?)\1|([^\s'\";&|)<>]+))")


# --------------------------------------------------------------------------- predicates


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
    return isinstance(_metadata(turn).get(FRAGMENT_KEY), dict)


def has_presented_placement(turns: list) -> bool:
    """Whether this projection orders these rows: a card was anchored, or a row was placed.

    An anchored card counts from the moment it is recorded, so the answer never goes back
    to False when its turn is later discarded and the card cannot be placed.
    """
    for turn in turns:
        metadata = _metadata(turn)
        if isinstance(metadata.get(FRAGMENT_KEY), dict) or isinstance(
            metadata.get(PLACEMENT_KEY), dict
        ):
            return True
        if isinstance(metadata.get(ANCHOR_KEY), dict) and is_present_file_turn(turn):
            return True
    return False


# --------------------------------------------------------------------------- live anchor


def presenting_call_anchor(
    parts: list[dict], *, files: list[str], title: str | None, seq: int | None
) -> dict | None:
    """The anchor for a card presented now, given the open agent turn's parts.

    1. exactly one open call whose input runs ``present-file`` and names this file;
    2. otherwise exactly one open call of any kind (a script running ``present-file``);
    3. otherwise ``None``: the card is matched by name when read, or stays where it is.
    """
    answered = {
        part.get("tool_use_id")
        for part in parts
        if isinstance(part, dict) and part.get("type") == "tool_result"
    }
    open_calls = [
        part
        for part in parts
        if _is_call(part) and part["id"] not in answered and part.get("name") != PRESENT_FILE_TOOL
    ]
    naming = [part for part in open_calls if _names_file(part, files, title)]
    if len(naming) == 1:
        call = naming[0]
    elif not naming and len(open_calls) == 1:
        call = open_calls[0]
    else:
        return None
    anchor: dict[str, Any] = {"tool_use_id": call["id"]}
    if seq is not None and seq > 0:
        anchor["seq"] = seq
    return anchor


# --------------------------------------------------------------------------- projection


def place_presented_files(turns: list[dict], session_id: str) -> list[dict]:
    """Move each unplaced card to where it was presented, in one pass over ``turns``."""
    pending = [
        index
        for index, turn in enumerate(turns)
        if is_present_file_turn(turn) and not isinstance(_metadata(turn).get(PLACEMENT_KEY), dict)
    ]
    if not pending:
        return turns

    anchors: dict[int, str] = {}
    legacy: list[int] = []
    for index in pending:
        anchor = _metadata(turns[index]).get(ANCHOR_KEY)
        call_id = anchor.get("tool_use_id") if isinstance(anchor, dict) else None
        if isinstance(call_id, str) and call_id:
            anchors[index] = call_id
        else:
            legacy.append(index)

    # One pass: where each anchored call sits, the present-file calls a name match can
    # use, and the human turns that bound a search.
    wanted = set(anchors.values())
    call_rows: dict[str, list[int]] = {}
    # Names a present-file call mentions -> its (row, call id), in row order.
    mentioned: dict[tuple[str, str], list[tuple[int, str]]] = {}
    awkward: list[tuple[int, dict]] = []
    human: list[int] = []
    session_starts: list[int] = []
    for row_index, turn in enumerate(turns):
        if not isinstance(turn, dict):
            continue
        if turn.get("role") == "user":
            human.append(row_index)
            if timeline(turn.get("metadata")) is None:
                # An untimed human turn starts a new request; a timed one may steer.
                session_starts.append(row_index)
            continue
        if not _is_agent_row(turn):
            continue
        for part in turn["parts"]:
            if not _is_call(part):
                continue
            if part["id"] in wanted:
                call_rows.setdefault(part["id"], []).append(row_index)
            if not legacy or part.get("name") == PRESENT_FILE_TOOL:
                continue
            texts = _present_file_texts(part)
            if not texts:
                continue
            awkward.append((row_index, part))
            for key in _mentions(texts):
                mentioned.setdefault(key, []).append((row_index, part["id"]))

    targets: dict[int, dict[str, list[int]]] = {}
    for index in pending:
        found = (
            _anchored_target(index, anchors[index], call_rows, session_starts, len(turns))
            if index in anchors
            else _named_target(index, turns[index], mentioned, awkward, human, len(turns))
        )
        if found is None:
            continue
        row_index, call_id = found
        root = _root_call(turns[row_index]["parts"], call_id)
        targets.setdefault(row_index, {}).setdefault(root, []).append(index)

    if not targets:
        return turns
    moved = {index for groups in targets.values() for cards in groups.values() for index in cards}
    result: list[dict] = []
    for row_index, turn in enumerate(turns):
        if row_index in moved:
            continue
        groups = targets.get(row_index)
        if groups is None:
            result.append(turn)
            continue
        result.extend(_split(turn, groups, turns, session_id))
    return result


# --------------------------------------------------------------------------- matching


def _anchored_target(
    index: int, call_id: str, call_rows: dict[str, list[int]], starts: list[int], end: int
) -> tuple[int, str] | None:
    """The first row after the card holding its call, before the next new request."""
    position = bisect_right(starts, index)
    stop = starts[position] if position < len(starts) else end
    for row_index in call_rows.get(call_id, ()):
        if index < row_index < stop:
            return row_index, call_id
    return None


def _named_target(
    index: int,
    card: dict,
    mentioned: dict[tuple[str, str], list[tuple[int, str]]],
    awkward: list[tuple[int, dict]],
    human: list[int],
    end: int,
) -> tuple[int, str] | None:
    """The one call up to the next human turn that ran ``present-file`` for this file."""
    files, title = _card_names(card)
    if not files and not title:
        return None
    position = bisect_right(human, index)
    stop = human[position] if position < len(human) else end
    keys = [("file", name) for name in files] + ([("title", title)] if title else [])
    found: dict[str, int] = {}
    for key in keys:
        if _plain(key[1]):
            calls = mentioned.get(key, [])
            first = bisect_right(calls, (index, "\uffff"))
            for row, call_id in calls[first:]:
                if row >= stop:
                    break
                found.setdefault(call_id, row)
            continue
        # A name a token cannot hold (spaces, quotes): match it in place.
        for row, part in awkward:
            if index < row < stop and _names_file(part, files, title):
                found.setdefault(part["id"], row)
    if len(found) != 1:
        return None
    ((call_id, row),) = found.items()
    return row, call_id


def _card_names(card: dict) -> tuple[list[str], str | None]:
    names = _metadata(card).get(NAMES_KEY)
    if isinstance(names, dict):
        files = [name for name in names.get("files") or [] if isinstance(name, str) and name]
        title = names.get("title") if isinstance(names.get("title"), str) else None
        return files, title or None
    # An older card records only its display name: the file's name, or its --title.
    name = _card_name(card)
    return ([name], name) if name else ([], None)


def _card_name(card: dict) -> str:
    for part in card.get("parts") or []:
        if _is_card_part(part) and isinstance(part.get("input"), dict):
            return str(part["input"].get("name") or "")
    return ""


def _names_file(part: dict, files: list[str], title: str | None) -> bool:
    """Whether the call runs ``present-file`` and names this file exactly."""
    texts = _present_file_texts(part)
    if not texts:
        return False
    keys = _mentions(texts)
    for name in files:
        if (("file", name) in keys) if _plain(name) else _in_place(name, texts):
            return True
    return bool(title) and ("title", title) in keys


def _present_file_texts(part: dict) -> list[str]:
    return [text for text in _strings(part.get("input")) if PRESENT_FILE_COMMAND in text]


def _mentions(texts: list[str]) -> set[tuple[str, str]]:
    """The file names (last path components of operands) and ``--title`` values used."""
    keys: set[tuple[str, str]] = set()
    for text in texts:
        for operand in _OPERAND_SPLIT.split(text):
            if operand:
                keys.add(("file", operand.rsplit("/", 1)[-1]))
        for match in _TITLE.finditer(text):
            keys.add(("title", match.group(2) if match.group(2) is not None else match.group(3)))
    return keys


def _plain(name: str) -> bool:
    """A name an operand token can hold whole."""
    return bool(name) and _OPERAND_SPLIT.search(name) is None and "/" not in name


def _in_place(name: str, texts: list[str]) -> bool:
    pattern = re.compile(_NAME_BEFORE + re.escape(name) + _NAME_AFTER)
    return any(name in text and pattern.search(text) for text in texts)


def _strings(value: object) -> list[str]:
    """The string values of a tool input, without serialising it."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


# --------------------------------------------------------------------------- split


def _split(
    row: dict, groups: dict[str, list[int]], turns: list[dict], session_id: str
) -> list[dict]:
    """``[before, cards…]`` for each presenting call, in call order, then ``rest``."""
    parts = [part for part in row["parts"] if isinstance(part, dict)]
    position = {
        part["id"]: index
        for index, part in reversed(list(enumerate(parts)))
        if _is_call(part) and part["id"] in groups
    }
    roots = sorted(groups, key=position.__getitem__)
    cuts = [position[root] for root in roots]

    segments: list[list[dict]] = [[] for _ in range(len(roots) + 1)]
    segment_of_call: dict[str, int] = {}
    for index, part in enumerate(parts):
        segment = bisect_right(cuts, index - 1)
        # A result stays with its call, and a subagent's work with the subagent's call.
        owner = part.get("tool_use_id") if part.get("type") == "tool_result" else None
        owner = owner if owner in segment_of_call else part.get("parent_tool_use_id")
        if isinstance(owner, str) and owner in segment_of_call:
            segment = segment_of_call[owner]
        if _is_call(part):
            segment_of_call[part["id"]] = segment
        segments[segment].append(part)

    in_progress = row.get("in_progress") is True
    metadata = _metadata(row)
    source_stamp = timeline(metadata) or {}
    source_turn_id = source_stamp.get("source_turn_id", row.get("id"))
    cards = [[turns[index] for index in groups[root]] for root in roots]
    seqs = [[_anchor_seq(card) for card in group] for group in cards]
    span = next((seq for group in seqs for seq in group if seq), None)

    rows: list[dict] = []
    for number, root in enumerate(roots):
        before_meta = {k: v for k, v in metadata.items() if k not in _ACCOUNTING_KEYS}
        before_meta[FRAGMENT_KEY] = {"call_id": root, "source_turn_id": row.get("id")}
        live_seq = next((seq for seq in seqs[number] if seq), None)
        _set_stamp(
            before_meta,
            _fragment_stamp(segments[number], cards[number][0], live_seq, span, in_progress),
            source_turn_id,
            terminal=False,
        )
        before = {
            **row,
            "id": str(uuid.uuid5(_NAMESPACE, f"{session_id}:{root}:before")),
            "parts": segments[number],
            "content": _joined_text(segments[number]),
            # The work before a card happened before it was presented.
            "created_at": cards[number][0].get("created_at") or row.get("created_at"),
            "metadata": before_meta,
        }
        before.pop("in_progress", None)
        rows.append(before)
        rows.extend(_placed(card, row, root) for card in cards[number])

    rest_parts = segments[-1]
    rest_meta = dict(metadata)
    rest_meta[FRAGMENT_KEY] = {"source_turn_id": row.get("id"), "rest": True}
    last_seq = next((seq for group in reversed(seqs) for seq in reversed(group) if seq), None)
    _set_stamp(
        rest_meta,
        _fragment_stamp(rest_parts, cards[-1][-1], last_seq, span, in_progress),
        source_turn_id,
        terminal=source_stamp.get("source_turn_terminal", True),
    )
    rest_text = _joined_text(rest_parts)
    if not rest_text and not _has_text_part(parts):
        # Prose kept only as the turn's content (legacy rows) stays on its last row.
        rest_text = str(row.get("content") or "")
    rows.append({**row, "parts": rest_parts, "content": rest_text, "metadata": rest_meta})
    return rows


def _placed(card: dict, row: dict, call_id: str) -> dict:
    metadata = dict(_metadata(card))
    metadata[PLACEMENT_KEY] = {"call_id": call_id, "source_turn_id": row.get("id")}
    return {**card, "metadata": metadata}


def _anchor_seq(card: dict) -> int | None:
    anchor = _metadata(card).get(ANCHOR_KEY)
    seq = anchor.get("seq") if isinstance(anchor, dict) else None
    return seq if type(seq) is int and seq > 0 else None


def _fragment_stamp(
    parts: list[dict], card: dict, seq: int | None, span: int | None, in_progress: bool
) -> dict | None:
    """The row's own stamps; while the turn runs, else the card's log position.

    The live stamp lets a client reconcile its live view against these rows by item.
    """
    stamps = [stamp for part in parts if (stamp := timeline(part)) is not None]
    if stamps:
        return dict(min(stamps, key=lambda stamp: stamp["seq"]))
    if not in_progress or seq is None or span is None:
        return None
    stamp = observation(seq, str(card.get("created_at") or ""))
    if timeline({TIMELINE_KEY: stamp}) is None:
        return None
    return {**stamp, "span_seq": span}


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


# --------------------------------------------------------------------------- helpers


def _metadata(turn: object) -> dict:
    metadata = turn.get("metadata") if isinstance(turn, dict) else None
    return metadata if isinstance(metadata, dict) else {}


def _is_card_part(part: object) -> bool:
    return (
        isinstance(part, dict)
        and part.get("type") == "tool_use"
        and part.get("name") == PRESENT_FILE_TOOL
    )


def _is_call(part: object) -> bool:
    return (
        isinstance(part, dict)
        and part.get("type") == "tool_use"
        and isinstance(part.get("id"), str)
        and bool(part["id"])
    )


def _is_agent_row(row: object) -> bool:
    return (
        isinstance(row, dict)
        and row.get("role") == "assistant"
        and isinstance(row.get("parts"), list)
        and not is_present_file_turn(row)
    )


def _root_call(parts: list[dict], call_id: str) -> str:
    """A call made inside a subagent belongs to the subagent's own call in this row."""
    parents = {part["id"]: part.get("parent_tool_use_id") for part in parts if _is_call(part)}
    current = call_id
    seen = {current}
    while isinstance(parents.get(current), str) and parents[current] in parents:
        current = parents[current]
        if current in seen:
            break
        seen.add(current)
    return current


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
