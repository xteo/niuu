"""The present-file card placement projection (LEX-2929), as a pure function."""

from __future__ import annotations

import copy
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace

from niuu.domain.conversation_timeline import TIMELINE_KEY, observation, project_timeline
from niuu.domain.presented_placement import (
    ANCHOR_KEY,
    FRAGMENT_KEY,
    NAMES_KEY,
    PLACEMENT_KEY,
    place_presented_files,
    presenting_call_anchor,
)
from niuu.domain.text_projection import projection_revision, repair_legacy_turn, repair_marker
from tests.test_domain.test_text_projection_repair import captured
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


def _card(
    card_id: str = "card-1",
    name: str = "report.pdf",
    anchor: dict | None = None,
    names: dict | None = None,
) -> dict:
    metadata = {"present_file": True, "usage": {}, "cost": None, "model": None}
    if anchor is not None:
        metadata[ANCHOR_KEY] = anchor
    if names is not None:
        metadata[NAMES_KEY] = names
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


def _user(text: str = "go", **metadata) -> dict:
    return {"id": f"u-{text}", "role": "user", "content": text, "parts": [], "metadata": metadata}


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


def _ids(turns: list[dict]) -> list[str]:
    return [turn["id"] for turn in turns]


# --------------------------------------------------------------------------- shape and ids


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
    # The rest keeps the turn's id and accounting; the row before has the call's id.
    assert after["id"] == "turn-1" and after["metadata"]["usage"] == {"output_tokens": 9}
    assert "usage" not in before["metadata"] and "cost" not in before["metadata"]
    assert before["content"] == "Looked." and after["content"] == "Done."
    assert before["created_at"] == CARD_AT
    assert before["metadata"][FRAGMENT_KEY] == {"call_id": "t2", "source_turn_id": "turn-1"}
    assert card["metadata"][PLACEMENT_KEY] == {"call_id": "t2", "source_turn_id": "turn-1"}
    assert TIMELINE_KEY not in before["metadata"] and TIMELINE_KEY not in after["metadata"]


def test_the_row_before_has_the_same_id_running_finished_and_reloaded():
    """The card is the last thing in the turn: the shape never changes, only the rest."""
    card = _card(anchor={"tool_use_id": "t2", "seq": 12})
    running = {
        **_agent([_call("t1", "ls"), _res("t1"), _call("t2", "present-file x")], "in-progress"),
        "in_progress": True,
        "metadata": {"status": "in_progress"},
    }
    live = project_timeline([_user(), card, running], SID)
    finished_turn = _agent(
        [_call("t1", "ls"), _res("t1"), _call("t2", "present-file x"), _res("t2")]
    )
    finished = project_timeline([_user(), card, finished_turn], SID)
    reloaded = project_timeline(copy.deepcopy(finished), SID)

    assert [kind for kind, *_ in _rows(live)] == ["user", "assistant", "card", "assistant"]
    assert _rows(finished)[3] == ("assistant", [])
    assert finished[3]["id"] == "turn-1" and finished[3]["metadata"]["usage"]
    assert live[1]["id"] == finished[1]["id"] == reloaded[1]["id"]
    assert reloaded == finished
    revisions = {projection_revision(rows) for rows in (live, finished, reloaded)}
    assert revisions == {"text-items-1:0;presented-1"}


def test_open_turn_keeps_one_in_progress_row_after_the_card():
    turn = {
        **_agent([_call("t1", "present-file x")], turn_id="in-progress"),
        "in_progress": True,
        "metadata": {"status": "in_progress"},
    }
    placed = place_presented_files(
        [_user(), _card(anchor={"tool_use_id": "t1", "seq": 12}), turn], SID
    )
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1"]),
        ("card", "card-1"),
        ("assistant", []),
    ]
    before, after = placed[1], placed[3]
    assert "in_progress" not in before and after["in_progress"] is True
    assert "status" not in before["metadata"] and after["metadata"]["status"] == "in_progress"
    # The open turn's rows carry the card's log position, so a client reconciling its live
    # view matches items across them; the revision does not count that stamp as timed.
    for row, terminal in ((before, False), (after, True)):
        stamp = row["metadata"][TIMELINE_KEY]
        assert stamp["seq"] == 12 and stamp["span_seq"] == 12 and stamp["fragment"] is True
        assert stamp["source_turn_terminal"] is terminal
    assert projection_revision(placed) == "text-items-1:0;presented-1"


def test_two_cards_from_one_call_share_one_row_before_them():
    """A loop presents c1, then c2, from the same still-open call."""
    one = {
        **_agent([_call("t1", "for f in a b; do present-file $f; done")], "in-progress"),
        "in_progress": True,
    }
    c1 = _card("c1", "a", anchor={"tool_use_id": "t1", "seq": 5})
    c2 = _card("c2", "b", anchor={"tool_use_id": "t1", "seq": 6})
    first = project_timeline([_user(), c1, one], SID)
    both = project_timeline([_user(), c1, c2, one], SID)
    done = project_timeline(
        [_user(), c1, c2, _agent([_call("t1", "for f in a b; do present-file $f; done")])], SID
    )
    assert _rows(both) == [
        ("user",),
        ("assistant", ["t1"]),
        ("card", "c1"),
        ("card", "c2"),
        ("assistant", []),
    ]
    assert first[1]["id"] == both[1]["id"] == done[1]["id"]
    assert len(set(_ids(done))) == len(done)


def test_two_parallel_present_file_calls():
    """Two Bash calls open at once, each presenting its own file."""
    parts = [
        _call("a", "present-file ~/tmp/a.pdf"),
        _call("b", "present-file ~/tmp/b.pdf"),
        _res("b"),
        _res("a"),
        _txt("Both."),
    ]
    anchor_a = presenting_call_anchor(parts[:2], files=["a.pdf"], title=None, seq=4)
    anchor_b = presenting_call_anchor(parts[:2], files=["b.pdf"], title=None, seq=5)
    assert anchor_a == {"tool_use_id": "a", "seq": 4}
    assert anchor_b == {"tool_use_id": "b", "seq": 5}
    # b's card was presented first; each card sits after its own call.
    placed = project_timeline(
        [
            _user(),
            _card("cb", "b.pdf", anchor=anchor_b),
            _card("ca", "a.pdf", anchor=anchor_a),
            _agent(parts),
        ],
        SID,
    )
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["a", "a"]),
        ("card", "ca"),
        ("assistant", ["b", "b"]),
        ("card", "cb"),
        ("assistant", ["Both."]),
    ]
    assert len(set(_ids(placed))) == len(placed)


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


# --------------------------------------------------------------------------- finality


def test_placement_is_idempotent_and_survives_the_timeline_projection():
    turn = _agent([_call("t1", "present-file x"), _res("t1"), _txt("Done.")])
    once = project_timeline([_user(), _card(anchor={"tool_use_id": "t1"}), turn], SID)
    assert project_timeline(copy.deepcopy(once), SID) == once
    assert place_presented_files(copy.deepcopy(once), SID) == once


def test_a_placed_card_is_never_matched_again():
    """Reloaded rows, then a continuation (no human turn) presents the same name again."""
    first = _agent([_call("t1", "present-file ~/tmp/report.pdf"), _res("t1"), _txt("Here.")])
    loaded = project_timeline([_user(), _card(), first], SID)
    later = _agent(
        [_call("t9", "present-file ~/tmp/report.pdf"), _res("t9"), _txt("Again.")], "turn-2"
    )
    again = project_timeline([*copy.deepcopy(loaded), later], SID)
    assert again[: len(loaded)] == loaded
    assert again[-1]["id"] == "turn-2" and len(set(_ids(again))) == len(again)


def test_unresolved_anchor_leaves_the_card_where_it_was():
    """The anchored turn was discarded (a room reply), or is past the next request."""
    discarded = [_user(), _card(anchor={"tool_use_id": "gone", "seq": 3})]
    assert place_presented_files(discarded, SID) == discarded
    # The revision counted the anchored card when it was recorded; it does not flip back.
    assert projection_revision(discarded) == "text-items-1:0;presented-1"
    later = _agent([_call("gone", "present-file x"), _txt("x")])
    past_request = [_user("a"), _card(anchor={"tool_use_id": "gone"}), _user("b"), later]
    assert place_presented_files(past_request, SID) == past_request


def test_two_cards_on_one_call_keep_their_stored_order():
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
    assert [row for row in _rows(placed) if row[0] == "card"] == [("card", "c1"), ("card", "c2")]


# --------------------------------------------------------------------------- the live anchor


def test_presenting_call_anchor_chooses_one_call_or_none():
    named = [_call("t1", "present-file ~/a.pdf"), _call("t2", "sleep 1")]
    assert presenting_call_anchor(named, files=["a.pdf"], title=None, seq=7) == {
        "tool_use_id": "t1",
        "seq": 7,
    }
    script = [_call("t1", "python run.py"), _call("t0", "ls"), _res("t0")]
    assert presenting_call_anchor(script, files=["a.pdf"], title=None, seq=None) == {
        "tool_use_id": "t1"
    }
    # Two open calls, neither naming the file: never "the last one".
    two = [_call("t1", "python run.py"), _call("t2", "make")]
    assert presenting_call_anchor(two, files=["a.pdf"], title=None, seq=3) is None
    # Two open calls both naming it: ambiguous.
    twice = [_call("t1", "present-file a.pdf"), _call("t2", "present-file ./a.pdf")]
    assert presenting_call_anchor(twice, files=["a.pdf"], title=None, seq=3) is None
    assert (
        presenting_call_anchor([_call("t1", "ls"), _res("t1")], files=[], title=None, seq=3) is None
    )
    titled = [_call("t1", "present-file x.bin --title 'Q3 Report'"), _call("t2", "make")]
    assert presenting_call_anchor(titled, files=["x2.bin"], title="Q3 Report", seq=None) == {
        "tool_use_id": "t1"
    }


# --------------------------------------------------------------------------- name matching


def test_names_match_exactly_never_as_substrings():
    for card_name, command in (
        ("report.pdf", "present-file ~/tmp/new-report.pdf"),
        ("a.pdf", "present-file ~/tmp/data.pdf"),
        ("report.pdf", "present-file ~/tmp/report.pdf.bak"),
    ):
        turns = [_user(), _card(name=card_name), _agent([_call("t1", command), _txt("Ok")])]
        assert place_presented_files(turns, SID) == turns, (card_name, command)
    for command in (
        "present-file ~/tmp/report.pdf",
        "present-file 'report.pdf' --caption x",
        'cd ~/tmp && present-file "/home/u/report.pdf"; echo done',
        "present-file report.pdf",
    ):
        turns = [_user(), _card(), _agent([_call("t1", command), _txt("Ok")])]
        assert _rows(place_presented_files(turns, SID))[2] == ("card", "card-1"), command


def test_two_files_with_overlapping_names_each_find_their_call():
    turn = _agent(
        [
            _call("t1", "present-file ~/tmp/new-report.pdf"),
            _call("t2", "present-file ~/tmp/report.pdf"),
            _txt("Ok"),
        ]
    )
    placed = place_presented_files(
        [_user(), _card("c-new", "new-report.pdf"), _card("c-old", "report.pdf"), turn], SID
    )
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1"]),
        ("card", "c-new"),
        ("assistant", ["t2"]),
        ("card", "c-old"),
        ("assistant", ["Ok"]),
    ]


def test_a_title_matches_only_as_a_title():
    names = {"files": ["x.bin"], "title": "Report"}
    as_path = _agent([_call("t1", "present-file ~/Report"), _txt("Ok")])
    turns = [_user(), _card(name="Report", names=names), as_path]
    assert place_presented_files(turns, SID) == turns
    as_title = _agent([_call("t1", "present-file ~/x2.bin --title Report"), _txt("Ok")])
    placed = place_presented_files([_user(), _card(name="Report", names=names), as_title], SID)
    assert _rows(placed)[2] == ("card", "card-1")


def test_idle_card_then_a_later_present_file_of_another_file():
    turns = [
        _user(),
        _agent([_txt("Done.")], "turn-0"),
        _card(name="a.pdf"),
        _agent([_call("t1", "present-file ~/tmp/data.pdf"), _txt("Here.")], "turn-1"),
    ]
    assert place_presented_files(turns, SID) == turns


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


def test_legacy_card_needs_the_command_and_stops_at_the_next_human_turn():
    no_command = [_user(), _card(), _agent([_call("t1", "cat ~/tmp/report.pdf"), _txt("Ok")])]
    assert place_presented_files(no_command, SID) == no_command
    later = _agent([_call("t1", "present-file ~/tmp/report.pdf"), _txt("Ok")])
    past_human = [_user("a"), _card(), _user("b"), later]
    assert place_presented_files(past_human, SID) == past_human


def test_legacy_content_only_turn_keeps_its_prose_on_the_last_row():
    turn = _agent([_call("t1", "present-file ~/tmp/report.pdf"), _call("t2", "ls")])
    turn["content"] = "Prose kept only as content."
    placed = place_presented_files([_user(), _card(), turn], SID)
    assert placed[1]["content"] == "" and placed[3]["content"] == "Prose kept only as content."


def test_legacy_log_rebuilds_with_the_card_in_place():
    """An old session's log: the card row (no anchor) lands before the agent's turn row."""
    turn = _agent([_call("t1", "ls"), _call("t2", "present-file ~/tmp/report.pdf"), _txt("Ok")])
    entries = [
        SessionLogEntry(
            session_id=SID,
            seq=index + 1,
            kind="conversation.turn",
            payload={"type": "conversation.turn", "turn": row},
            ts=datetime(2026, 12, 4, 11, 0, index, tzinfo=UTC),
        )
        for index, row in enumerate([_user(), _card(), turn])
    ]
    assert _rows(rebuild_turns(entries).turns) == [
        ("user",),
        ("assistant", ["t1", "t2"]),
        ("card", "card-1"),
        ("assistant", ["Ok"]),
    ]


def test_verified_repair_still_applies_to_a_turn_that_holds_a_card():
    """A legacy prose-only row with a card is repaired first, then split around the card."""
    frames, original, candidate = captured()
    repaired = repair_legacy_turn(original, candidate, source_head=9)
    card = _card(anchor={"tool_use_id": "call"})
    rows = [
        *frames,
        SimpleNamespace(
            session_id="session",
            seq=10,
            kind="conversation.turn",
            request_id=None,
            ts=None,
            payload={"turn": card},
        ),
        SimpleNamespace(
            session_id="session",
            seq=11,
            kind="conversation.turn",
            request_id=None,
            ts=None,
            payload={"turn": original},
        ),
        SimpleNamespace(
            session_id="session",
            seq=12,
            kind="conversation.projection",
            request_id=None,
            ts=None,
            payload=repair_marker([repaired]),
        ),
    ]
    rebuilt = rebuild_turns(rows).turns
    assert [row["id"] for row in rebuilt][1:] == ["card-1", repaired["id"]]
    before, rest = rebuilt[0], rebuilt[2]
    assert [p["type"] for p in before["parts"]] == ["text", "tool_use", "tool_result"]
    assert before["parts"][0]["text"].startswith("Checking café.")
    assert [p.get("text") for p in rest["parts"]] == ["**Done.** 東京"]


# --------------------------------------------------------------------------- steering


def _stamped(part: dict, seq: int, span: int = 2) -> dict:
    return {**part, TIMELINE_KEY: {**observation(seq, CARD_AT), "span_seq": span}}


def _timed_user(text: str, seq: int) -> dict:
    return _user(text, **{TIMELINE_KEY: observation(seq, CARD_AT)})


def test_a_card_is_not_a_barrier_for_steering():
    """Steer, then present: the work before the steer stays above the steer."""
    turn = _agent(
        [
            _stamped(_call("t1", "ls"), 2),
            _stamped(_res("t1"), 3),
            _stamped(_call("t2", "present-file x"), 5),
            _stamped(_res("t2"), 8),
            _stamped(_txt("Done."), 9),
        ]
    )
    stored = [
        _timed_user("go", 1),
        _timed_user("steer", 4),
        _card(anchor={"tool_use_id": "t2", "seq": 6}),
        turn,
    ]
    placed = project_timeline(stored, SID)
    assert _rows(placed) == [
        ("user",),
        ("assistant", ["t1", "t1"]),
        ("user",),
        ("assistant", ["t2", "t2"]),
        ("card", "card-1"),
        ("assistant", ["Done."]),
    ]
    assert [row["id"] for row in placed if row["role"] == "user"] == ["u-go", "u-steer"]
    assert project_timeline(copy.deepcopy(placed), SID) == placed
    assert projection_revision(placed).endswith(";timeline-1;presented-1")


def test_stamped_turn_splits_with_its_own_stamps():
    turn = _agent(
        [
            _stamped(_call("t1", "present-file x"), 3),
            _stamped(_res("t1"), 6),
            _stamped(_txt("Done."), 8),
        ]
    )
    placed = project_timeline([_user(), _card(anchor={"tool_use_id": "t1", "seq": 5}), turn], SID)
    before, after = placed[1], placed[3]
    assert before["metadata"][TIMELINE_KEY]["seq"] == 3
    assert after["metadata"][TIMELINE_KEY]["seq"] == 8
    assert before["id"] != after["id"]
    assert project_timeline(copy.deepcopy(placed), SID) == placed


# --------------------------------------------------------------------------- performance


def _many_cards(exchanges: int, lost: int, *, anchored: bool = True) -> list[dict]:
    """Exchanges of a card and a 50-part agent row, then cards whose anchor never resolves."""
    turns: list[dict] = []
    for exchange in range(exchanges):
        calls = [_call(f"c{exchange}-{i}", f"echo {i}") for i in range(24)]
        parts = [p for call in calls for p in (call, _res(call["id"]))]
        parts += [_call(f"p{exchange}", f"present-file ~/f{exchange}.pdf"), _txt("ok")]
        anchor = {"tool_use_id": f"p{exchange}"} if anchored else None
        turns.append(_card(f"k{exchange}", f"f{exchange}.pdf", anchor=anchor))
        turns.append(_agent(parts, f"turn-{exchange}"))
    for index in range(lost):
        turns.append(_user(f"lost{index}"))
        turns.append(_card(f"lost{index}", "x.pdf", anchor={"tool_use_id": f"gone{index}"}))
    return turns


def _fastest(turns: list[dict]) -> float:
    timings = []
    for _ in range(3):
        started = time.perf_counter()
        project_timeline(turns, SID)
        timings.append(time.perf_counter() - started)
    return min(timings)


def _traced() -> bool:
    """Coverage (or a debugger) slows every line several times over."""
    monitoring = getattr(sys, "monitoring", None)
    return sys.gettrace() is not None or bool(
        monitoring and monitoring.get_tool(monitoring.COVERAGE_ID)
    )


def test_projection_stays_fast_with_many_cards():
    """2,000 cards (300 with anchors that never resolve) in 4,000 rows of 50 parts."""
    turns = _many_cards(1700, 300)
    assert len(turns) == 4000
    assert sum(1 for t in turns if t["metadata"].get("present_file")) == 2000
    legacy = _many_cards(1700, 300, anchored=False)

    full, full_legacy = _fastest(turns), _fastest(legacy)
    # Linear, not per card per row: four times the conversation costs about four times
    # as much (a quadratic pass costs sixteen). Holds under coverage and parallel runs.
    quarter = _fastest(_many_cards(425, 75))
    quarter_legacy = _fastest(_many_cards(425, 75, anchored=False))
    assert full < 8 * quarter, (full, quarter)
    assert full_legacy < 8 * quarter_legacy, (full_legacy, quarter_legacy)
    # The absolute bound (measured ~80 ms on Thor) only means something untraced.
    if not _traced():
        assert full < 0.15 and full_legacy < 0.15, (full, full_legacy)
        placed = project_timeline(turns, SID)
        assert _fastest(placed) < 0.15
