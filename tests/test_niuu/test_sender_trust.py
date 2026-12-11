"""Sender trust: which sources may be recorded as the owner (LEX-3153)."""

from __future__ import annotations

import logging
import os

import httpx
import pytest

from niuu.adapters.tailscale_whois import TailscaleLocalApiWhois
from niuu.config import SenderTrustConfig
from niuu.domain.message_sender import SenderError, user_sender, voice_call_sender
from niuu.domain.services.sender_trust import (
    SENDER_SOURCE_HEADER,
    SENDER_TRUST_HEADER,
    SenderSource,
    SenderTrust,
    SenderTrustConfigError,
    SourceVerdict,
    build_sender_trust,
    judge_stamped_sender,
    presented_source,
    read_local_token,
    sender_trust_stamp,
)
from niuu.ports.peer_identity import PeerIdentity, PeerIdentityError, PeerIdentityPort
from niuu.sender_trust_wiring import sender_trust_from_config

OWNER = "owner@example.com"
TOKEN = "local-token-value"

OWN_PHONE = "100.100.1.1"
OWN_TAGGED = "100.100.1.2"
OTHER_LOGIN = "100.100.1.3"
HOST = "100.66.123.128"


class FakeWhois(PeerIdentityPort):
    """Whois answers by address; an address mapped to an exception raises it."""

    def __init__(self, answers: dict[str, PeerIdentity | Exception | None]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def whois(self, address: str) -> PeerIdentity | None:
        self.asked.append(address)
        answer = self.answers.get(address)
        if isinstance(answer, Exception):
            raise answer
        return answer


def tailnet() -> FakeWhois:
    return FakeWhois(
        {
            OWN_PHONE: PeerIdentity(login=OWNER, tags=(), node="owners-iphone"),
            OWN_TAGGED: PeerIdentity(login=OWNER, tags=("tag:agent",), node="spark"),
            OTHER_LOGIN: PeerIdentity(login="guest@example.com", tags=(), node="guest-mac"),
        }
    )


def trust(mode: str = "enforce", whois: PeerIdentityPort | None = None) -> SenderTrust:
    return SenderTrust(
        mode=mode, owner_logins=[OWNER], local_token=TOKEN, peer_identity=whois or tailnet()
    )


async def classify(peer: str | None, token: str | None = None, server: str = HOST):
    return await trust().classify(peer_host=peer, server_host=server, presented_token=token)


class TestClassify:
    @pytest.mark.parametrize(
        ("peer", "token", "source"),
        [
            (OWN_PHONE, None, SenderSource.OWNER_DEVICE),
            (OWN_TAGGED, None, SenderSource.TAILNET_TAGGED),
            (OTHER_LOGIN, None, SenderSource.TAILNET_OTHER_LOGIN),
            ("192.168.1.20", None, SenderSource.LAN),
            ("203.0.113.5", None, SenderSource.NO_WHOIS),
            ("8.8.8.8", None, SenderSource.NO_WHOIS),
            ("10.1.2.3", None, SenderSource.LAN),
            ("100.64.9.9", None, SenderSource.NO_WHOIS),
            ("127.0.0.1", None, SenderSource.LOCAL_NO_TOKEN),
            ("127.0.0.1", "wrong", SenderSource.LOCAL_NO_TOKEN),
            ("127.0.0.1", TOKEN, SenderSource.LOCAL_TOKEN),
            ("::1", TOKEN, SenderSource.LOCAL_TOKEN),
            ("::ffff:127.0.0.1", TOKEN, SenderSource.LOCAL_TOKEN),
            (HOST, None, SenderSource.LOCAL_NO_TOKEN),
            (HOST, TOKEN, SenderSource.LOCAL_TOKEN),
            ("testclient", None, SenderSource.NO_WHOIS),
            (None, None, SenderSource.NO_WHOIS),
        ],
    )
    async def test_each_source_class(self, peer, token, source):
        verdict = await classify(peer, token)

        assert verdict.source is source
        assert verdict.identified is (
            source in (SenderSource.OWNER_DEVICE, SenderSource.LOCAL_TOKEN)
        )

    async def test_a_token_from_the_tailnet_identifies_nobody(self):
        verdict = await classify(OTHER_LOGIN, TOKEN)

        assert verdict.source is SenderSource.TAILNET_OTHER_LOGIN

    async def test_the_owner_login_matches_without_case(self):
        whois = FakeWhois({OWN_PHONE: PeerIdentity(login="Owner@Example.com", tags=(), node="p")})

        verdict = await trust(whois=whois).classify(
            peer_host=OWN_PHONE, server_host=HOST, presented_token=None
        )

        assert verdict.source is SenderSource.OWNER_DEVICE
        assert "Owner@Example.com" in verdict.peer

    async def test_without_a_token_file_no_local_caller_is_identified(self):
        no_token = SenderTrust(mode="enforce", owner_logins=[OWNER], peer_identity=tailnet())

        verdict = await no_token.classify(
            peer_host="127.0.0.1", server_host=HOST, presented_token=TOKEN
        )

        assert verdict.source is SenderSource.LOCAL_NO_TOKEN

    async def test_local_callers_never_ask_whois(self):
        whois = tailnet()
        await trust(whois=whois).classify(
            peer_host="127.0.0.1", server_host=HOST, presented_token=None
        )

        assert whois.asked == []


class TestForwardedAndInternal:
    """LEX-3153 r1: a relayed request is local; Forge's own hop carries its credential."""

    @pytest.mark.parametrize("peer", [OWN_PHONE, "8.8.8.8", "127.0.0.1", HOST, None])
    async def test_a_forwarded_request_without_the_token_is_unidentified(self, peer):
        verdict = await trust().classify(
            peer_host=peer, server_host=HOST, presented_token=None, forwarded=True
        )

        assert verdict.source is SenderSource.FORWARDED
        assert not verdict.identified
        assert verdict.peer.startswith("via ")

    @pytest.mark.parametrize("peer", ["127.0.0.1", "::1", HOST])
    async def test_the_local_token_through_a_proxy_on_this_host_is_identified(self, peer):
        verdict = await trust().classify(
            peer_host=peer, server_host=HOST, presented_token=TOKEN, forwarded=True
        )

        assert verdict.source is SenderSource.LOCAL_TOKEN

    @pytest.mark.parametrize("which", ["local", "internal"])
    @pytest.mark.parametrize("peer", [OWN_PHONE, OTHER_LOGIN, "8.8.8.8"])
    async def test_a_remote_peer_with_a_token_and_a_forwarding_header_is_unidentified(
        self, which, peer
    ):
        """LEX-3153 r2 (Opus M1, Codex P2): fails on 7bda80b7d."""
        sender_trust = trust()
        token = TOKEN if which == "local" else sender_trust.internal_token

        verdict = await sender_trust.classify(
            peer_host=peer, server_host=HOST, presented_token=token, forwarded=True
        )

        assert verdict.source is SenderSource.FORWARDED

    async def test_the_internal_credential_is_never_accepted_on_a_forwarded_request(self):
        sender_trust = trust()

        verdict = await sender_trust.classify(
            peer_host="127.0.0.1",
            server_host=HOST,
            presented_token=sender_trust.internal_token,
            forwarded=True,
        )

        assert verdict.source is SenderSource.FORWARDED

    @pytest.mark.parametrize("which", ["local", "internal"])
    async def test_a_remote_peer_with_a_token_is_judged_by_whois(self, which):
        sender_trust = trust()
        token = TOKEN if which == "local" else sender_trust.internal_token

        verdict = await sender_trust.classify(
            peer_host=OTHER_LOGIN, server_host=HOST, presented_token=token
        )

        assert verdict.source is SenderSource.TAILNET_OTHER_LOGIN

    @pytest.mark.parametrize("error", [RuntimeError("boom"), OSError("socket"), KeyError("x")])
    @pytest.mark.parametrize("mode", ["enforce", "log"])
    async def test_any_whois_error_is_an_unanswered_whois_never_an_exception(
        self, mode, error, caplog
    ):
        """LEX-3153 r2: fails on 7bda80b7d (only PeerIdentityError was caught)."""
        with caplog.at_level(logging.ERROR):
            verdict = await trust(mode, FakeWhois({OWN_PHONE: error})).verdict_for(
                peer_host=OWN_PHONE, server_host=HOST, presented_token=None
            )

        assert verdict == SourceVerdict(SenderSource.WHOIS_UNANSWERED, OWN_PHONE)
        assert type(error).__name__ in caplog.text
        assert caplog.records[-1].exc_info is not None

    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            ({}, (None, False)),
            ({"x-forge-sender-token": "t"}, ("t", False)),
            ({"x-forwarded-for": OWN_PHONE}, (None, True)),
            ({"forwarded": f"for={OWN_PHONE}"}, (None, True)),
            ({"x-real-ip": OWN_PHONE}, (None, True)),
        ],
    )
    def test_presented_source_reads_the_token_and_forwarding(self, headers, expected):
        assert presented_source(headers) == expected

    async def test_forges_internal_hop_is_identified_from_this_host_only(self):
        sender_trust = trust()
        internal = sender_trust.internal_token

        local = await sender_trust.classify(
            peer_host=HOST, server_host=HOST, presented_token=internal
        )
        remote = await sender_trust.classify(
            peer_host=OTHER_LOGIN, server_host=HOST, presented_token=internal
        )

        assert internal
        assert local.source is SenderSource.FORGE_INTERNAL and local.identified
        assert remote.source is SenderSource.TAILNET_OTHER_LOGIN

    def test_the_internal_credential_is_per_instance_and_absent_when_off(self):
        assert trust().internal_token != trust().internal_token
        assert SenderTrust(mode="off").internal_token is None

    async def test_a_non_json_whois_answer_changes_nothing_in_log_mode(self, monkeypatch):
        monkeypatch.setattr(
            httpx,
            "AsyncHTTPTransport",
            lambda *, uds: httpx.MockTransport(lambda _: httpx.Response(200, text="oops")),
        )
        whois = TailscaleLocalApiWhois(socket_path="/run/ts.sock", timeout_seconds=2.0)
        sender_trust = trust("log", whois)

        verdict = await sender_trust.verdict_for(
            peer_host=OWN_PHONE, server_host=HOST, presented_token=None
        )

        assert verdict.source is SenderSource.WHOIS_UNANSWERED
        assert sender_trust.note(verdict, path="messages", sender_kind="user") is False


class TestVerdictFor:
    async def test_off_never_classifies(self):
        whois = tailnet()
        off = SenderTrust(mode="off", peer_identity=whois)

        assert not off.active
        assert (
            await off.verdict_for(peer_host=OTHER_LOGIN, server_host=HOST, presented_token=None)
            is None
        )
        assert whois.asked == []

    async def test_an_identified_source_has_no_verdict(self):
        verdict = await trust().verdict_for(
            peer_host=OWN_PHONE, server_host=HOST, presented_token=None
        )

        assert verdict is None

    async def test_an_unidentified_source_has_one(self):
        verdict = await trust().verdict_for(
            peer_host=OTHER_LOGIN, server_host=HOST, presented_token=None
        )

        assert verdict is not None and verdict.source is SenderSource.TAILNET_OTHER_LOGIN

    @pytest.mark.parametrize("mode", ["enforce", "log"])
    async def test_an_unanswered_whois_is_an_unidentified_source(self, mode, caplog):
        whois = FakeWhois({OWN_PHONE: PeerIdentityError("socket gone")})

        with caplog.at_level(logging.ERROR):
            verdict = await trust(mode, whois).verdict_for(
                peer_host=OWN_PHONE, server_host=HOST, presented_token=None
            )

        assert verdict == SourceVerdict(SenderSource.WHOIS_UNANSWERED, OWN_PHONE)
        assert "whois could not classify" in caplog.text
        assert "socket gone" in caplog.text


class TestNote:
    VERDICT = SourceVerdict(SenderSource.TAILNET_TAGGED, "tag:agent owner@example.com spark")

    def test_log_mode_logs_one_line_and_does_not_act(self, caplog):
        with caplog.at_level(logging.WARNING):
            acts = trust("log").note(self.VERDICT, path="messages", sender_kind="user")

        assert acts is False
        assert len(caplog.records) == 1
        line = caplog.records[0].getMessage()
        assert "enforce would not record" in line
        assert "source=tailnet_tagged" in line
        assert "peer=tag:agent owner@example.com spark" in line
        assert "path=messages" in line

    def test_enforce_acts(self, caplog):
        with caplog.at_level(logging.WARNING):
            assert trust().note(self.VERDICT, path="messages", sender_kind="voice_call")
        assert "sender_trust enforce" in caplog.text

    def test_broker_headers_follow_the_mode(self):
        assert trust().broker_headers(None) == {}
        assert trust().broker_headers(self.VERDICT) == {
            SENDER_TRUST_HEADER: "demote",
            SENDER_SOURCE_HEADER: f"tailnet_tagged {self.VERDICT.peer}",
        }
        assert trust("log").broker_headers(self.VERDICT)[SENDER_TRUST_HEADER] == "log"


class TestStampedSender:
    def test_no_stamp_or_no_header_passes(self):
        assert sender_trust_stamp({}) is None
        assert judge_stamped_sender(None, user_sender(), explicit=True, path="p") == user_sender()

    def test_an_unknown_stamp_reads_as_demote(self):
        assert sender_trust_stamp({SENDER_TRUST_HEADER: "allow"}) == ("demote", "unknown")

    def test_log_keeps_the_sender_and_logs(self, caplog):
        stamp = sender_trust_stamp({SENDER_TRUST_HEADER: "log", SENDER_SOURCE_HEADER: "lan x"})
        with caplog.at_level(logging.WARNING):
            sender = judge_stamped_sender(stamp, user_sender(), explicit=False, path="ws/session")

        assert sender == user_sender()
        assert "source=lan x path=ws/session" in caplog.text

    def test_demote_turns_an_inferred_owner_into_an_unidentified_sender(self):
        stamp = ("demote", "tailnet_other_login guest@example.com")

        assert judge_stamped_sender(stamp, voice_call_sender(), explicit=False, path="p") == {
            "kind": "agent",
            "sub_kind": "unknown",
        }

    def test_demote_refuses_a_named_owner(self):
        with pytest.raises(SenderError, match="this connection: tailnet_other_login"):
            judge_stamped_sender(
                ("demote", "tailnet_other_login guest@example.com"),
                user_sender(),
                explicit=True,
                path="p",
            )

    def test_a_non_human_sender_is_never_touched(self):
        automation = {"kind": "agent", "sub_kind": "automation", "name": "dispatcher"}

        assert judge_stamped_sender(("demote", "lan"), automation, explicit=True, path="p") == (
            automation
        )


class TestConfiguration:
    def test_an_unknown_mode_is_fatal(self):
        with pytest.raises(SenderTrustConfigError, match="off, log or enforce"):
            SenderTrust(mode="strict")  # type: ignore[arg-type]

    @pytest.mark.parametrize("mode", ["log", "enforce"])
    def test_active_without_owner_logins_is_fatal(self, mode):
        with pytest.raises(SenderTrustConfigError, match="owner_logins is empty"):
            SenderTrust(mode=mode, owner_logins=[" "], peer_identity=tailnet())

    def test_active_without_whois_is_fatal(self):
        with pytest.raises(SenderTrustConfigError, match="peer_identity"):
            SenderTrust(mode="log", owner_logins=[OWNER])

    def test_the_token_file_must_exist(self, tmp_path):
        with pytest.raises(SenderTrustConfigError, match="does not exist"):
            read_local_token(str(tmp_path / "missing"))

    def test_the_token_file_must_be_private(self, tmp_path):
        path = tmp_path / "token"
        path.write_text(TOKEN)
        path.chmod(0o640)

        with pytest.raises(SenderTrustConfigError, match="chmod 600"):
            read_local_token(str(path))

    def test_the_token_file_must_not_be_empty(self, tmp_path):
        path = tmp_path / "token"
        path.write_text("\n")
        path.chmod(0o600)

        with pytest.raises(SenderTrustConfigError, match="empty"):
            read_local_token(str(path))

    def test_the_token_file_must_be_this_users(self, tmp_path, monkeypatch):
        path = tmp_path / "token"
        path.write_text(TOKEN)
        path.chmod(0o600)
        monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)

        with pytest.raises(SenderTrustConfigError, match="not owned"):
            read_local_token(str(path))

    async def test_a_private_token_file_identifies_its_holder(self, tmp_path):
        path = tmp_path / "token"
        path.write_text(TOKEN + "\n")
        path.chmod(0o600)

        built = build_sender_trust(
            mode="enforce",
            owner_logins=[OWNER],
            local_token_file=str(path),
            peer_identity=tailnet(),
        )

        verdict = await built.classify(
            peer_host="127.0.0.1", server_host=HOST, presented_token=TOKEN
        )
        assert verdict.source is SenderSource.LOCAL_TOKEN

    def test_off_reads_no_token_file(self, tmp_path):
        built = build_sender_trust(
            mode="off",
            owner_logins=[],
            local_token_file=str(tmp_path / "missing"),
            peer_identity=None,
        )

        assert built.mode == "off"

    def test_the_default_config_is_off(self):
        assert sender_trust_from_config(SenderTrustConfig()).active is False

    def test_wiring_builds_the_configured_adapter(self):
        config = SenderTrustConfig(
            mode="log",
            owner_logins=[OWNER],
            peer_identity={
                "adapter": "niuu.adapters.tailscale_whois.TailscaleLocalApiWhois",
                "kwargs": {"socket_path": "/run/ts.sock", "timeout_seconds": 1.5},
            },
        )

        built = sender_trust_from_config(config)

        assert built.mode == "log"
        assert built._peer_identity._socket_path == "/run/ts.sock"


class TestTailscaleWhois:
    def _whois(self, monkeypatch, handler) -> TailscaleLocalApiWhois:
        seen: dict = {}

        def transport(*, uds: str):
            seen["uds"] = uds
            return httpx.MockTransport(handler)

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
        whois = TailscaleLocalApiWhois(socket_path="/run/ts.sock", timeout_seconds=2.0)
        whois.seen = seen  # type: ignore[attr-defined]
        return whois

    async def test_a_device_answers_its_login_tags_and_name(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/localapi/v0/whois"
            assert request.url.params["addr"] == OWN_PHONE
            return httpx.Response(
                200,
                json={
                    "Node": {"Name": "owners-iphone.tail.ts.net.", "Tags": None},
                    "UserProfile": {"LoginName": OWNER},
                },
            )

        whois = self._whois(monkeypatch, handler)

        assert await whois.whois(OWN_PHONE) == PeerIdentity(
            login=OWNER, tags=(), node="owners-iphone.tail.ts.net"
        )
        assert whois.seen["uds"] == "/run/ts.sock"

    async def test_a_tagged_node(self, monkeypatch):
        whois = self._whois(
            monkeypatch,
            lambda _: httpx.Response(
                200,
                json={
                    "Node": {"Name": "spark", "Tags": ["tag:agent"]},
                    "UserProfile": {"LoginName": "tagged-devices"},
                },
            ),
        )

        assert (await whois.whois(OWN_TAGGED)).tags == ("tag:agent",)

    async def test_not_found_is_no_peer(self, monkeypatch):
        whois = self._whois(monkeypatch, lambda _: httpx.Response(404, text="no match"))

        assert await whois.whois("192.168.1.20") is None

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(500, text="boom"),
            httpx.Response(200, text="<html>not json</html>"),
            httpx.Response(200, json={"Node": {}, "UserProfile": {}}),
            httpx.Response(
                200, json={"Node": {"Tags": "tag:x"}, "UserProfile": {"LoginName": "a"}}
            ),
        ],
    )
    async def test_any_other_answer_raises(self, monkeypatch, response):
        whois = self._whois(monkeypatch, lambda _: response)

        with pytest.raises(PeerIdentityError):
            await whois.whois(OWN_PHONE)

    async def test_an_unreachable_daemon_raises(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("no socket", request=request)

        whois = self._whois(monkeypatch, handler)

        with pytest.raises(PeerIdentityError, match="/run/ts.sock"):
            await whois.whois(OWN_PHONE)

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"socket_path": "", "timeout_seconds": 1.0}, "socket_path"),
            ({"socket_path": "/s", "timeout_seconds": 0}, "timeout_seconds"),
        ],
    )
    def test_configuration_is_checked(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            TailscaleLocalApiWhois(**kwargs)
