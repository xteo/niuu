"""The synthetic messages behind ``tests/fixtures/standby/slide-golden.json`` (LEX-3052).

The fixture is the ``slide`` contract shared with the app (LEX-3051): one slide of each
type (text, wide image, tall image, discreet), as Forge encodes it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from volundr.domain.standby import AgentIdentity, SlideImage, SlideMessage

GOLDEN_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "standby" / "slide-golden.json"

AT = datetime(2026, 12, 8, 12, 19, 0, tzinfo=UTC)
DWELL_ENDS = AT + timedelta(seconds=30)

STEVE = AgentIdentity(
    agent_id="steve", display_name="Steve", session="lexi-coordinator", role="Lexi Flight lead"
)
GRACE = AgentIdentity(
    agent_id="grace", display_name="Grace", session="horde-coordinator", role="coordinator"
)

TEXT = SlideMessage(
    notification_id="0b7f6f0e-8f0c-4a52-9d6c-2f3a1b1e0001",
    owner_id="owner-1",
    session_id="7d2c4c1e-3b8a-4d4f-9a51-6e0c2a7b0001",
    instance_id="56499f00-02b3-4d80-8137-09d6d3238056",
    session_name="lexi-coordinator",
    engine="claude",
    kind="milestone",
    at=AT,
    title="Build 2634 is on TestFlight",
    body=(
        "- **What's in it:** the Mac sidebar search, `LexiChat/Sidebar.swift`\n"
        "- **Waiting on you:** nothing\n\nMerged as `4f5d903` on integration."
    ),
    agent=STEVE,
)
WIDE = SlideMessage(
    notification_id="0b7f6f0e-8f0c-4a52-9d6c-2f3a1b1e0002",
    owner_id="owner-1",
    session_id="7d2c4c1e-3b8a-4d4f-9a51-6e0c2a7b0002",
    instance_id="56499f00-02b3-4d80-8137-09d6d3238056",
    session_name="horde-coordinator",
    engine="claude",
    kind="reply_ready",
    at=AT,
    title="Fleet utilisation this week",
    body="GPU hours by node, Monday to Sunday.",
    image=SlideImage(path="/unused", aspect=16 / 9, caption="fleet-week.png"),
    agent=GRACE,
)
TALL = SlideMessage(
    notification_id="0b7f6f0e-8f0c-4a52-9d6c-2f3a1b1e0003",
    owner_id="owner-1",
    session_id="7d2c4c1e-3b8a-4d4f-9a51-6e0c2a7b0003",
    instance_id="56499f00-02b3-4d80-8137-09d6d3238056",
    session_name="lex-3051-iphone-standby",
    engine="codex",
    kind="attention",
    at=AT,
    title="StandBy face on the simulator",
    body="Folded display, text slide. Compare with the spec's PNG.",
    image=SlideImage(path="/unused", aspect=0.4615, caption="folded-text.png"),
)
DISCREET = SlideMessage(
    notification_id="0b7f6f0e-8f0c-4a52-9d6c-2f3a1b1e0004",
    owner_id="owner-1",
    session_id="7d2c4c1e-3b8a-4d4f-9a51-6e0c2a7b0004",
    instance_id="56499f00-02b3-4d80-8137-09d6d3238056",
    session_name="lexi-coordinator",
    engine="claude",
    kind="decision",
    at=AT,
    title="Ship 2635 to beta?",
    body="Two options.",
    image=SlideImage(path="/unused", aspect=1.5, caption="chart.png"),
    agent=STEVE,
)
