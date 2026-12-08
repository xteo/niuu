"""The push gateway runs the StandBy slide show (LEX-3052), with a fake clock."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from tests.support.push_fakes import (
    MINI,
    START,
    THOR,
    Clock,
    FakeApns,
    FakeDeviceRepository,
    FakeGuildFeed,
    FakePushDeliveryRepository,
    alert_settings,
    device,
    gateway_settings,
    guild_notification,
)
from volundr.domain.push import ApnsResult, PushTestKind, PushTokenKind
from volundr.domain.push_ports import AgentDirectory, GuildFeedError
from volundr.domain.services.push_gateway import (
    LiveActivitySettings,
    PushGateway,
    PushGatewaySettings,
    StandbySettings,
)
from volundr.domain.standby import (
    STANDBY_PAYLOAD_MAX_BYTES,
    STANDBY_THUMBNAIL_PAYLOAD_KEY,
    AgentIdentity,
    StandbyPolicy,
)

PROJECT = "ec956870-f116-4730-85be-ae5c97c0e89c"
PUBLIC = "http://thor.tail737f2a.ts.net:8080"
STEVE = AgentIdentity(
    agent_id="steve", display_name="Steve", session="lexi-coordinator", role="Lexi Flight lead"
)


class FakeAgents(AgentDirectory):
    def __init__(self, *agents: AgentIdentity) -> None:
        self.by_session = {agent.session: agent for agent in agents}

    def lookup(self, session_name: str) -> AgentIdentity | None:
        return self.by_session.get(session_name)


def standby(**overrides) -> StandbySettings:
    values = {
        "enabled": True,
        "policy": StandbyPolicy(
            projects=frozenset({PROJECT}),
            kinds=frozenset({"milestone", "reply_ready", "attention", "decision", "error", "info"}),
            sources=frozenset({"agent"}),
            exclude_words=frozenset({"private", "personal", "health", "family"}),
            exclude_session_patterns=("*voice-runner*",),
            exclude_agents=frozenset(),
        ),
    }
    values.update(overrides)
    return StandbySettings(**values)


def settings(*, start_enabled: bool = False, **standby_overrides) -> PushGatewaySettings:
    return gateway_settings(
        live_activity=LiveActivitySettings(
            enabled=True,
            priority=10,
            stale_seconds=28800,
            start_enabled=start_enabled,
            start_min_interval_seconds=3600.0,
            relevance_score=10,
            standby=standby(**standby_overrides),
        ),
        public_api_url=PUBLIC,
    )


class Harness:
    def __init__(self, gateway_settings_: PushGatewaySettings | None = None) -> None:
        self.clock = Clock()
        self.feed = FakeGuildFeed()
        self.devices = FakeDeviceRepository(self.clock)
        self.deliveries = FakePushDeliveryRepository(self.clock)
        self.apns = FakeApns()
        self.gateway = PushGateway(
            self.feed,
            self.devices,
            self.deliveries,
            self.apns,
            gateway_settings_ or settings(),
            agents=FakeAgents(STEVE),
            clock=self.clock,
        )
        self.seq = 0

    async def started(self) -> Harness:
        self.feed.add_node(THOR)
        self.feed.add_node(MINI)
        await self.gateway.run_once()
        self.devices.add(device("live-1", PushTokenKind.LIVE_ACTIVITY))
        return self

    def say(self, notification_id: str, **overrides) -> None:
        """An allowed session posts a message now."""
        self.seq += 1
        values = {
            "seq": self.seq,
            "project_id": PROJECT,
            "session_name": "lex-3052-forge",
            "session_id": f"sess-{notification_id}",
            "created_at": self.clock.now,
        }
        values.update(overrides)
        self.feed.add(guild_notification(notification_id, **values))

    def live_pushes(self) -> list:
        return self.apns.of_type("liveactivity")

    def slides(self) -> list[dict | None]:
        return [push.payload["aps"]["content-state"].get("slide") for push in self.live_pushes()]

    def slide_ids(self) -> list[str | None]:
        return [
            slide["sessionID"].removeprefix("sess-") if slide else None for slide in self.slides()
        ]

    async def run_for(self, seconds: float, *, step: float = 5) -> None:
        elapsed = 0.0
        while elapsed < seconds:
            self.clock.advance(step)
            elapsed += step
            await self.gateway.run_once()


@pytest.fixture
async def harness() -> Harness:
    return await Harness().started()


class TestShow:
    async def test_one_priority_5_slide_per_30_seconds_newest_first(self, harness):
        for n in (1, 2, 3):
            harness.say(f"n-{n}")
            harness.clock.advance(1)
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-3"]

        await harness.run_for(29, step=1)
        assert len(harness.live_pushes()) == 1  # the first slide still dwells

        await harness.run_for(31, step=1)
        assert harness.slide_ids() == ["n-3", "n-2", "n-1"][: len(harness.live_pushes())]
        assert len(harness.live_pushes()) == 3
        assert {push.priority for push in harness.live_pushes()} == {5}

        times = [push.payload["aps"]["timestamp"] for push in harness.live_pushes()]
        assert [b - a for a, b in zip(times, times[1:], strict=False)] == [30, 30]

    async def test_the_slide_carries_its_dwell_end_and_a_short_stale_date(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()

        push = harness.live_pushes()[0]
        aps = push.payload["aps"]
        slide = aps["content-state"]["slide"]
        sent_swift = harness.clock.now.timestamp() - 978_307_200
        assert slide["dwellEnds"] == pytest.approx(sent_swift + 30)
        assert aps["stale-date"] == aps["timestamp"] + 1200
        assert aps["content-state"]["items"][0]["id"] == "n-1"

    async def test_after_a_cycle_it_holds_and_sends_nothing_but_the_heartbeat(self, harness):
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        await harness.run_for(120, step=5)

        # Two new slides, one cycle (n-1, n-2), then the hold.
        assert harness.slide_ids() == ["n-2", "n-1", "n-1", "n-2"]
        stats = harness.gateway.stats
        assert stats.standby_slides == 4
        assert stats.standby_holds == 1 and stats.standby_cycles == 1

        # The last slide went up at t=90; it is t=120 now.
        pushes = len(harness.live_pushes())
        await harness.run_for(560, step=10)
        assert len(harness.live_pushes()) == pushes  # nothing while holding

        await harness.run_for(10, step=10)
        assert len(harness.live_pushes()) == pushes + 1  # 600 s after the last push
        heartbeat = harness.live_pushes()[-1]
        assert heartbeat.priority == 5
        assert heartbeat.payload["aps"]["content-state"]["slide"]["sessionID"] == "sess-n-2"
        assert harness.gateway.stats.standby_heartbeats == 1

        await harness.run_for(300, step=10)
        assert len(harness.live_pushes()) == pushes + 1

    async def test_a_new_message_mid_dwell_waits_for_the_dwell_to_end(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.clock.advance(10)
        harness.say("n-2")
        await harness.gateway.run_once()

        assert harness.slide_ids() == ["n-1"]
        await harness.run_for(15, step=5)
        assert harness.slide_ids() == ["n-1"]
        await harness.run_for(5, step=5)
        assert harness.slide_ids() == ["n-1", "n-2"]

    async def test_an_immediate_kind_goes_out_at_once_at_priority_10(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.clock.advance(10)
        harness.say("n-2", kind="attention")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert [push.priority for push in pushes] == [5, 10]
        # Immediate, but no cut-off: the slide on screen stays until its dwell ends.
        assert harness.slide_ids() == ["n-1", "n-1"]
        assert pushes[1].payload["aps"]["content-state"]["items"][0]["id"] == "n-2"

        await harness.run_for(20, step=5)
        assert harness.slide_ids() == ["n-1", "n-1", "n-2"]

    async def test_an_immediate_kind_on_a_free_screen_is_one_priority_10_slide(self, harness):
        harness.say("n-1", kind="decision")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert harness.slide_ids() == ["n-1"]

    async def test_a_hidden_message_still_updates_the_card_but_is_no_slide(self, harness):
        harness.say("n-1", project_id="another-project")
        await harness.gateway.run_once()

        pushes = harness.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert harness.slides() == [None]
        assert harness.gateway.stats.standby_hidden == 1
        await harness.run_for(120)
        assert len(harness.live_pushes()) == 1

    async def test_excluded_sessions_never_show(self, harness):
        harness.say("n-1", session_name="lexi-voice-runner-g2")
        harness.say("n-2", session_name="personal-notes")
        await harness.gateway.run_once()
        await harness.run_for(60)
        assert all(slide is None for slide in harness.slides())
        assert harness.gateway.stats.standby_hidden == 2

    async def test_a_registered_agent_titles_its_slide(self, harness):
        harness.say("n-1", session_name="lexi-coordinator")
        await harness.gateway.run_once()
        slide = harness.slides()[0]
        assert slide["agentName"] == "Steve" and slide["agentID"] == "steve"

    async def test_discreet_slides_carry_no_text(self):
        h = await Harness(settings(discreet=True)).started()
        h.say("n-1", body="Secret plan")
        await h.gateway.run_once()
        slide = h.slides()[0]
        assert slide["discreet"] is True and slide["markdown"] == ""

    async def test_no_device_means_no_push_and_the_show_waits(self):
        h = Harness()
        h.feed.add_node(THOR)
        await h.gateway.run_once()
        h.say("n-1")
        await h.gateway.run_once()
        assert h.live_pushes() == []

        h.devices.add(device("live-1", PushTokenKind.LIVE_ACTIVITY))
        h.clock.advance(5)
        await h.gateway.run_once()
        assert h.slide_ids() == ["n-1"]

    async def test_a_slide_stays_due_while_no_node_answers(self, harness):
        harness.say("n-1")
        harness.clock.advance(1)
        harness.say("n-2")
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-2"]

        harness.feed.down = {node: GuildFeedError("down") for node in (THOR, MINI)}
        await harness.run_for(30)
        assert harness.slide_ids() == ["n-2"]

        harness.feed.down = {}
        harness.clock.advance(30)  # past the node retry wait
        await harness.gateway.run_once()
        assert harness.slide_ids() == ["n-2", "n-1"]

    async def test_the_loop_wakes_for_the_end_of_a_dwell(self, harness):
        assert harness.gateway._wait_seconds() == 30.0  # the poll interval
        harness.say("n-1")
        await harness.gateway.run_once()
        harness.say("n-2")
        await harness.gateway.run_once()
        harness.clock.advance(12)
        assert harness.gateway._wait_seconds() == pytest.approx(18)

    async def test_status_reports_the_show(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        status = harness.gateway.status()
        assert status["standby"] == {
            "enabled": True,
            "discreet": False,
            "images": True,
            "dwell_seconds": 30.0,
            "shows": 1,
            "holding": 0,
            "pending": 0,
        }
        for key in (
            "standby_slides",
            "standby_cycles",
            "standby_holds",
            "standby_media_slides",
            "standby_text_fallbacks",
            "standby_trims",
            "standby_hidden",
            "standby_heartbeats",
        ):
            assert key in status
        assert status["standby_slides"] == 1


class TestMedia:
    def picture(self, h: Harness, notification_id: str, *, width=1600, height=900, **overrides):
        h.say(
            notification_id,
            image_url=f"/api/v1/forge/notifications/{notification_id}/image?instance_id={THOR}",
            image_thumbnail_url=(
                f"/api/v1/forge/notifications/{notification_id}/image?variant=thumb&instance_id={THOR}"
            ),
            image_width=width,
            image_height=height,
            image_alt="chart.png",
            **overrides,
        )

    async def test_the_thumbnail_rides_the_alert_and_the_slide_shows_it_after(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1")
        await harness.gateway.run_once()

        alert = harness.apns.of_type("alert")[0]
        assert alert.payload["aps"]["mutable-content"] == 1
        assert alert.payload[STANDBY_THUMBNAIL_PAYLOAD_KEY] == {
            "key": "n-1.png",
            "url": (
                f"{PUBLIC}/api/v1/forge/notifications/n-1/image?variant=standby&instance_id={THOR}"
            ),
        }
        # The alert went out before the slide in the same tick.
        assert harness.apns.sent.index(alert) < harness.apns.sent.index(harness.live_pushes()[0])
        media = harness.slides()[0]["media"]
        assert media == {
            "key": "n-1.png",
            "shape": "wide",
            "aspect": 1.7778,
            "caption": "chart.png",
        }
        assert harness.gateway.stats.standby_media_slides == 1
        assert harness.gateway.stats.standby_thumbnails_attached == 1

    async def test_a_portrait_image_is_tall(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1", width=900, height=1950)
        await harness.gateway.run_once()
        assert harness.slides()[0]["media"]["shape"] == "tall"

    async def test_no_media_until_the_carrying_notification_went_out(self, harness):
        harness.devices.add(device("alert-1"))
        harness.apns.answer("alert-1", ApnsResult(status_code=400, reason="BadTopic"))
        self.picture(harness, "n-1")
        await harness.gateway.run_once()

        assert "media" not in harness.slides()[0]
        assert harness.gateway.stats.standby_text_fallbacks == 1
        assert harness.gateway.stats.standby_media_slides == 0

    async def test_an_alert_the_policy_holds_back_carries_no_media(self):
        h = await Harness(
            replace(settings(), alerts=alert_settings(kinds=frozenset({"decision"})))
        ).started()
        h.devices.add(device("alert-1"))
        self.picture(h, "n-1")
        await h.gateway.run_once()
        assert h.apns.of_type("alert") == []
        assert "media" not in h.slides()[0]

    async def test_images_off_never_attaches_a_thumbnail(self):
        h = await Harness(settings(images=False)).started()
        h.devices.add(device("alert-1"))
        self.picture(h, "n-1")
        await h.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in h.apns.of_type("alert")[0].payload
        assert "media" not in h.slides()[0]
        assert h.gateway.stats.standby_text_fallbacks == 0

    async def test_a_hidden_message_gets_no_thumbnail(self, harness):
        harness.devices.add(device("alert-1"))
        self.picture(harness, "n-1", project_id="another-project")
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload

    async def test_a_pending_image_is_a_text_slide(self, harness):
        harness.devices.add(device("alert-1"))
        harness.say("n-1", image_url="/api/v1/forge/notifications/n-1/image")
        await harness.gateway.run_once()
        assert STANDBY_THUMBNAIL_PAYLOAD_KEY not in harness.apns.of_type("alert")[0].payload
        assert "media" not in harness.slides()[0]


class TestSize:
    async def test_the_worst_case_payload_stays_within_3_8_kb(self, harness):
        harness.devices.add(device("alert-1"))
        long_title = "T" * 200
        body = "\n\n".join(f"## Section {n}\n\n" + "é" * 300 for n in range(10))
        for n in range(3):
            harness.say(
                f"n-{n}",
                title=long_title,
                body=body,
                session_name="lexi-coordinator",
                image_url=f"/api/v1/forge/notifications/n-{n}/image?instance_id={THOR}",
                image_width=1600,
                image_height=900,
                image_alt="c" * 300,
            )
            harness.clock.advance(1)
        await harness.gateway.run_once()
        await harness.run_for(90, step=5)

        assert len(harness.live_pushes()) >= 3
        for push in harness.live_pushes():
            assert len(push.body()) <= STANDBY_PAYLOAD_MAX_BYTES
        assert harness.gateway.stats.standby_trims >= 3

    async def test_a_trimmed_slide_is_logged(self, harness, caplog):
        harness.say("n-1", body="\n\n".join(["para " + "x" * 400] * 10))
        with caplog.at_level("INFO", logger="volundr.domain.services.push_gateway"):
            await harness.gateway.run_once()
        assert "StandBy slide n-1 of owner dev-user trimmed" in caplog.text
        payload = json.loads(harness.live_pushes()[0].body())
        assert len(payload["aps"]["content-state"]["slide"]["markdown"].encode()) <= 1500


class TestRestart:
    async def test_a_quiet_resume_start_when_ios_ended_the_activity(self):
        h = await Harness(settings(start_enabled=True)).started()
        h.devices.add(device("start-1", PushTokenKind.LIVE_ACTIVITY_START))
        h.apns.answer("live-1", ApnsResult(status_code=410, reason="Unregistered"))
        h.say("n-1")
        await h.gateway.run_once()

        starts = [p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]
        assert len(starts) == 1
        aps = starts[0].payload["aps"]
        assert aps["alert"] == {"title": "StandBy slideshow resumed", "body": "Thor"}
        assert "sound" not in aps and starts[0].priority == 5
        assert aps["content-state"]["slide"]["sessionID"] == "sess-n-1"

        # At most once per start interval, even across later slides.
        h.say("n-2")
        await h.run_for(60, step=5)
        assert len([p for p in h.live_pushes() if p.payload["aps"]["event"] == "start"]) == 1


class TestOff:
    async def test_off_by_default_the_card_is_unchanged(self):
        h = Harness(gateway_settings(public_api_url=PUBLIC))
        await h.started()
        h.say("n-1")
        await h.gateway.run_once()
        pushes = h.live_pushes()
        assert len(pushes) == 1 and pushes[0].priority == 10
        assert "slide" not in pushes[0].payload["aps"]["content-state"]
        assert (
            pushes[0].payload["aps"]["stale-date"] == pushes[0].payload["aps"]["timestamp"] + 28800
        )
        assert h.gateway.status()["standby"]["enabled"] is False

    async def test_the_operator_test_push_carries_the_slide(self, harness):
        harness.say("n-1")
        await harness.gateway.run_once()
        results = await harness.gateway.send_test(
            "dev-user", PushTestKind.LIVE_ACTIVITY, title="t", body="b"
        )
        assert results and results[0].accepted
        assert harness.live_pushes()[-1].payload["aps"]["content-state"]["slide"]

    async def test_media_bookkeeping_is_pruned_with_the_show(self, harness):
        harness.devices.add(device("alert-1"))
        harness.say(
            "n-1",
            image_url=f"/api/v1/forge/notifications/n-1/image?instance_id={THOR}",
            image_width=10,
            image_height=10,
        )
        await harness.gateway.run_once()
        assert harness.gateway._media_sent == {"n-1"}
        harness.gateway._shows.clear()
        harness.clock.advance(400)
        await harness.gateway.run_once()
        assert harness.gateway._media_sent == set()


def test_settings_are_checked():
    with pytest.raises(ValueError):
        standby(dwell_seconds=0)
    with pytest.raises(ValueError):
        standby(cycle_slides=0)
    assert StandbySettings.off().enabled is False
    assert START  # the shared clock's start is the fakes'


async def test_an_owner_without_a_live_activity_owes_no_immediate_update():
    h = Harness()
    h.feed.add_node(THOR)
    await h.gateway.run_once()
    h.devices.add(device("alert-1"))
    h.say("n-1", kind="attention")
    await h.gateway.run_once()
    assert h.gateway._live_owed == set()
