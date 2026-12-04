"""The present-file card placement projection (LEX-2929), as a pure function."""

from __future__ import annotations

import copy
from datetime import UTC, datetime

from niuu.domain.conversation_timeline import TIMELINE_KEY, observation, project_timeline
from niuu.domain.presented_placement import (
    ANCHOR_KEY,
    FRAGMENT_KEY,
    PLACEMENT_KEY,
    place_presented_files,
    presenting_call_anchor,
)
from niuu.domain.text_projection import projection_revision
from volundr.domain.models import SessionLogEntry
from volundr.domain.services.transcript_rebuild import rebuild_turns

SID = "session-1"
CARD_AT = "2026-12-04T11:00:30+00:00"


def _call(call_id: str, command: str, **extra) -> dict:
    return {
        "type": "tool_use",
        "id": call_id,
        "name": "Bash",
        "input": {"command": command},
        **extra,
    }


def _res(call_id: str) -> dict:
    return {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}


def _txt(text: str) -> dict:
    return {"type": "text", "text": text}


def _card(card_id: str = "card-1", name: str = "report.pdf", anchor: dict | None = None) -> dict:
    metadata = {"present_file": True, "usage": {}, "cost": None, "model": None}
    if anchor is not None:
        metadata[ANCHOR_KEY] = anchor
    return {
        "id": card_id,
        "role": "assistant",
        "content": name,
        "parts": [
            {
                "type": "tool_use",
                "id": f"pf_{card_id}",
                "name": "present_file",
                "input": {"file_id": f"pf_{card_id}", "name": name, "mime": "x", "size": 1},
            }
        ],
        "created_at": CARD_AT,
        "metadata": metadata,
    }


def _user(text: str = "go") -> dict:
    return {"id": f"u-{text}", "role": "user", "content": text, "parts": [], "metadata": {}}


def _agent(parts: list[dict], turn_id: str = "turn-1", **extra) -> dict:
    content = "\n".join(p["text"] for p in parts if p.get("type") == "text")
    return {
        "id": turn_id,
        "role": "assistant",
        "content": content,
        "parts": parts,
        "created_at": "2026-12-04T11:02:00+00:00",
        "metadata": {"usage": {"output_tokens": 9}, "cost": 0.1},
        **extra,
    }


def _rows(turns: list[dict]) -> list[tuple]:
    out = []
    for turn in turns:
        if turn["metadata"].get("present_file"):
            out.append(("card", turn["id"]))
            continue
        items = [p.get("id") or p.get("tool_use_id") or p.get("text") for p in turn["parts"]]
        out.append((turn["role"], items) if turn["role"] == "assistant" else ("user",))
    return out


# --------------------------------------------------------------------------- placement


def test_anchored_card_splits_the_turn_after_the_presenting_call():
    turn = _agent(
        [_call("t1", "ls"), _res("t1"), _txt("Looked."), _call("t2", "present-file x")]
        + [_res("t2"), _call("t3", "rm y"), _res("t3"), _txt("Done.")]
    )
    placed = place_presented_files([_user(), _card(anchor={"tool_use_id": "t2"}), turn], SID)
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1", "t1", "Looked.", "t2", "t2"]),
        ("card", "card-1"),
        ("assistant", ["t3", "t3", "Done."]),
    ]
    before, card, after = placed[1], placed[2], placed[3]
    # The rest keeps the turn's id and accounting; the part before has a stable new id.
    assert after["id"] == "turn-1" and after["metadata"]["usage"] == {"output_tokens": 9}
    assert before["id"] != "turn-1" and "usage" not in before["metadata"]
    assert before["content"] == "Looked." and after["content"] == "Done."
    assert before["created_at"] == CARD_AT
    assert before["metadata"][FRAGMENT_KEY] == {"card_id": "card-1", "source_turn_id": "turn-1"}
    assert card["metadata"][PLACEMENT_KEY] == {"source_turn_id": "turn-1"}
    # Unstamped finished rows stay unstamped.
    assert TIMELINE_KEY not in before["metadata"] and TIMELINE_KEY not in after["metadata"]


def test_placement_is_idempotent_and_survives_the_timeline_projection():
    turn = _agent([_call("t1", "present-file x"), _res("t1"), _txt("Done.")])
    once = project_timeline([_user(), _card(anchor={"tool_use_id": "t1"}), turn], SID)
    assert project_timeline(copy.deepcopy(once), SID) == once
    assert place_presented_files(copy.deepcopy(once), SID) == once


def test_card_moves_after_a_finished_turn_with_nothing_after_the_call():
    turn = _agent([_txt("Here."), _call("t1", "present-file x"), _res("t1")])
    placed = place_presented_files([_user(), _card(anchor={"tool_use_id": "t1"}), turn], SID)
    assert _rows(placed) == [("user",), ("assistant", ["Here.", "t1", "t1"]), ("card", "card-1")]
    assert placed[1] is turn


def test_open_turn_keeps_one_in_progress_row_after_the_card():
    turn = {
        **_agent([_call("t1", "present-file x")], turn_id="in-progress"),
        "in_progress": True,
        "metadata": {"status": "in_progress"},
    }
    card = _card(anchor={"tool_use_id": "t1", "seq": 12})
    placed = place_presented_files([_user(), card, turn], SID)
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1"]),
        ("card", "card-1"),
        ("assistant", []),
    ]
    before, after = placed[1], placed[3]
    assert "in_progress" not in before and after["in_progress"] is True
    assert "status" not in before["metadata"] and after["metadata"]["status"] == "in_progress"
    # The open turn's rows carry the card's log position, so a client reconciling its
    # live view matches items across them; the revision does not count it as timed.
    for row, terminal in ((before, False), (after, True)):
        stamp = row["metadata"][TIMELINE_KEY]
        assert stamp["seq"] == 12 and stamp["span_seq"] == 12 and stamp["fragment"] is True
        assert stamp["source_turn_terminal"] is terminal
    assert projection_revision(placed).endswith(":0;presented-1")


def test_results_and_subagent_work_stay_with_their_call():
    turn = _agent(
        [
            _call("task", "Task: review"),
            _call("inner", "present-file x", parent_tool_use_id="task"),
            _call("other", "pwd"),
            _call("inner2", "cat y", parent_tool_use_id="task"),
            _res("inner"),
            _res("inner2"),
            _res("other"),
            _res("task"),
            _txt("Reviewed."),
        ]
    )
    placed = place_presented_files([_user(), _card(anchor={"tool_use_id": "inner"}), turn], SID)
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["task", "inner", "inner2", "inner", "inner2", "task"]),
        ("card", "card-1"),
        ("assistant", ["other", "other", "Reviewed."]),
    ]


def test_anchor_not_found_leaves_the_card_where_it_was():
    turn = _agent([_call("t9", "ls"), _txt("Done.")])
    turns = [_user(), _card(anchor={"tool_use_id": "gone"}), turn]
    assert place_presented_files(turns, SID) == turns
    assert projection_revision(turns).endswith(":0")


def test_two_cards_on_one_call_keep_their_order():
    turn = _agent([_call("t1", "for f in a b; do present-file $f; done"), _res("t1"), _txt("Ok")])
    placed = place_presented_files(
        [
            _user(),
            _card("c1", "a", anchor={"tool_use_id": "t1"}),
            _card("c2", "b", anchor={"tool_use_id": "t1"}),
            turn,
        ],
        SID,
    )
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1", "t1"]),
        ("card", "c1"),
        ("card", "c2"),
        ("assistant", ["Ok"]),
    ]
    assert len({row["id"] for row in placed}) == len(placed)


# --------------------------------------------------------------------------- legacy cards


def test_legacy_card_is_placed_by_its_one_present_file_call():
    turn = _agent(
        [_call("t1", "ls"), _call("t2", "present-file ~/tmp/report.pdf"), _res("t2"), _txt("Ok")]
    )
    placed = place_presented_files([_user(), _card(), turn], SID)
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1", "t2", "t2"]),
        ("card", "card-1"),
        ("assistant", ["Ok"]),
    ]


def test_legacy_card_with_two_matching_calls_is_left_alone():
    turn = _agent(
        [
            _call("t1", "present-file ~/tmp/report.pdf"),
            _txt("Updated it."),
            _call("t2", "present-file ~/tmp/report.pdf"),
            _txt("Ok"),
        ]
    )
    turns = [_user(), _card(), turn]
    assert place_presented_files(turns, SID) == turns


def test_legacy_card_needs_the_file_name_and_the_command():
    other_file = _agent([_call("t1", "present-file ~/tmp/notes.md"), _txt("Ok")])
    no_command = _agent([_call("t1", "cat ~/tmp/report.pdf"), _txt("Ok")])
    for turn in (other_file, no_command):
        turns = [_user(), _card(), turn]
        assert place_presented_files(turns, SID) == turns


def test_legacy_card_never_looks_past_the_next_human_turn():
    later = _agent([_call("t1", "present-file ~/tmp/report.pdf"), _txt("Ok")])
    turns = [_user("a"), _card(), _user("b"), later]
    assert place_presented_files(turns, SID) == turns


def test_legacy_content_only_turn_keeps_its_prose_on_the_last_row():
    turn = _agent([_call("t1", "present-file ~/tmp/report.pdf"), _call("t2", "ls")])
    turn["content"] = "Prose kept only as content."
    placed = place_presented_files([_user(), _card(), turn], SID)
    assert placed[1]["content"] == "" and placed[3]["content"] == "Prose kept only as content."


def test_legacy_log_rebuilds_with_the_card_in_place():
    """An old session's log: the card row (no anchor) lands before the agent's turn row."""
    turn = _agent([_call("t1", "ls"), _call("t2", "present-file ~/tmp/report.pdf"), _txt("Ok")])
    rows = [_user(), _card(), turn]
    entries = [
        SessionLogEntry(
            session_id=SID,
            seq=index + 1,
            kind="conversation.turn",
            payload={"type": "conversation.turn", "turn": row},
            ts=datetime(2026, 12, 4, 11, 0, index, tzinfo=UTC),
        )
        for index, row in enumerate(rows)
    ]
    rebuilt = rebuild_turns(entries).turns
    assert _rows(rebuilt) == [
        ("user",),
        ("assistant", ["t1", "t2"]),
        ("card", "card-1"),
        ("assistant", ["Ok"]),
    ]


# --------------------------------------------------------------------------- stamped (Codex)


def _stamped(part: dict, seq: int) -> dict:
    return {**part, TIMELINE_KEY: {**observation(seq, CARD_AT), "span_seq": 3}}


def test_stamped_turn_splits_with_its_own_stamps_and_is_not_projected_again():
    turn = _agent(
        [
            _stamped(_call("t1", "present-file x"), 3),
            _stamped(_res("t1"), 6),
            _stamped(_txt("Done."), 8),
        ]
    )
    placed = project_timeline([_user(), _card(anchor={"tool_use_id": "t1", "seq": 5}), turn], SID)
    before, after = placed[1], placed[3]
    assert _rows(placed)[2] == ("card", "card-1")
    assert before["metadata"][TIMELINE_KEY]["seq"] == 3
    assert after["metadata"][TIMELINE_KEY]["seq"] == 8
    assert before["id"] != after["id"]
    # A second projection would have given both rows the same timeline fragment id.
    assert project_timeline(copy.deepcopy(placed), SID) == placed
    assert projection_revision(placed).endswith(";timeline-1;presented-1")


# --------------------------------------------------------------------------- live anchor


def test_presenting_call_anchor_prefers_the_open_present_file_call():
    parts = [_call("t1", "present-file a"), _res("t1"), _call("t2", "present-file b")]
    parts.append(_call("t3", "sleep 1"))
    assert presenting_call_anchor(parts, seq=7) == {"tool_use_id": "t2", "seq": 7}


def test_presenting_call_anchor_falls_to_the_latest_open_call_or_none():
    assert presenting_call_anchor([_call("t1", "python run.py")], seq=None) == {"tool_use_id": "t1"}
    assert presenting_call_anchor([_call("t1", "ls"), _res("t1"), _txt("x")], seq=3) is None
    assert presenting_call_anchor([], seq=3) is None
