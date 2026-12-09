"""Session display names (LEX-3096): contract, storage, REST, session tokens, MCP, facade."""

from __future__ import annotations

import uuid

import pytest

from niuu.domain.session_description import (
    DISPLAY_NAME_MAX_CHARS,
    SessionDescriptionPatch,
    normalize_display_name,
)
from tests.conftest import InMemorySessionRepository
from tests.support.forge_session import OWNER, PREFIX, TENANT, bearer, build_forge_app
from volundr.adapters.inbound.rest import SessionResponse
from volundr.adapters.outbound.broadcaster import InMemoryEventBroadcaster
from volundr.domain.models import EventType, Session

OWNER_HEADERS = {"x-auth-user-id": OWNER, "x-auth-tenant": TENANT}
JSON_RPC = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


# ------------------------------------------------------------------------------ contract


class TestContract:
    @pytest.mark.parametrize(
        ("value", "stored"),
        [
            ("Trainer", "Trainer"),
            ("  Lexi Health  ", "Lexi Health"),
            ("Ünïcode ✓ Name", "Ünïcode ✓ Name"),
            ("x" * DISPLAY_NAME_MAX_CHARS, "x" * DISPLAY_NAME_MAX_CHARS),
            (" " + "y" * DISPLAY_NAME_MAX_CHARS + " ", "y" * DISPLAY_NAME_MAX_CHARS),
            ("", None),
            ("   ", None),
            (" \n\t ", None),
            (None, None),
        ],
    )
    def test_accepted_values(self, value, stored) -> None:
        assert normalize_display_name(value) == stored

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("x" * (DISPLAY_NAME_MAX_CHARS + 1), "41 characters; use at most 40"),
            ("Two\nlines", "control characters or newlines"),
            ("Tab\there", "control characters"),
            ("Bell\x07", "control characters"),
            ("Esc\x1b[31m", "control characters"),
            ("C1\x85", "control characters"),
            ("Line break", "control characters"),
            ("Trainer\n", "control characters"),
        ],
    )
    def test_refused_values_say_what_to_fix(self, value, message) -> None:
        with pytest.raises(ValueError, match=message):
            normalize_display_name(value)

    def test_patch_carries_only_sent_keys(self) -> None:
        assert SessionDescriptionPatch(display_name=" Trainer ").changes() == {
            "display_name": "Trainer"
        }
        assert SessionDescriptionPatch(display_name="").changes() == {"display_name": None}
        assert SessionDescriptionPatch(short_description="x").changes() == {
            "short_description": "x"
        }


# ------------------------------------------------------------------------------ storage


class TestRepository:
    async def test_set_bumps_once_clear_and_no_stamp(self) -> None:
        repo = InMemorySessionRepository()
        session = await repo.create(Session(name="s"))
        later = session.created_at.replace(year=2099)
        stored = await repo.update_description(session.id, {"display_name": "Trainer"}, later)
        assert stored.display_name == "Trainer" and stored.updated_at == later
        again = await repo.update_description(
            session.id, {"display_name": "Trainer"}, later.replace(year=2100)
        )
        assert again.updated_at == later
        cleared = await repo.update_description(session.id, {"display_name": None}, later)
        assert cleared.display_name is None
        assert cleared.short_description_updated_at is None

    async def test_generic_update_never_overwrites_a_fresher_display_name(self) -> None:
        repo = InMemorySessionRepository()
        session = await repo.create(Session(name="s"))
        stale = await repo.get(session.id)
        await repo.update_description(session.id, {"display_name": "Health"}, session.created_at)
        saved = await repo.update(stale.model_copy(update={"message_count": 3}))
        assert saved.display_name == "Health"


class _Pool:
    """Enough of an asyncpg pool to drive the targeted and generic session writes."""

    def __init__(self, row) -> None:
        self.row = row
        self.sql: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.sql.append((sql, args))
        return self.row


class TestPostgresRepository:
    async def test_update_description_writes_display_name_only_when_sent(self) -> None:
        from volundr.adapters.outbound.postgres import PostgresSessionRepository

        session_id = uuid.uuid4()
        row = {"id": session_id, "name": "s", "display_name": "Trainer"}
        pool = _Pool(row)
        repo = PostgresSessionRepository(pool)
        repo._row_to_session = lambda r: Session(name="s", display_name=r["display_name"])
        now = object()
        stored = await repo.update_description(session_id, {"display_name": "Trainer"}, now)
        assert stored.display_name == "Trainer"
        sql, args = pool.sql[0]
        assert "display_name = CASE WHEN $7 THEN $8 ELSE display_name END" in sql
        assert "$8::text IS DISTINCT FROM display_name" in sql
        assert args == (session_id, False, None, False, None, now, True, "Trainer")
        await repo.update_description(session_id, {"short_description": "x"}, now)
        assert pool.sql[1][1][-2:] == (False, None)

    async def test_generic_update_returns_the_stored_display_name(self) -> None:
        from volundr.adapters.outbound.postgres import PostgresSessionRepository

        row = {
            "coordination": None,
            "coordination_revision": 0,
            "workload_config": "{}",
            "activity_state": None,
            "activity_metadata": "{}",
            "activity_state_since": None,
            "turn_started_at": None,
            "last_active": None,
            "display_name": "Fresher",
        }
        pool = _Pool(row)
        saved = await PostgresSessionRepository(pool).update(
            Session(name="s", display_name="stale")
        )
        assert saved.display_name == "Fresher"
        sql = pool.sql[0][0]
        assert "display_name" in sql.split("RETURNING", 1)[1]
        assert "display_name =" not in sql.split("RETURNING", 1)[0]


# ------------------------------------------------------------------------------ REST


class RecordingBroadcaster(InMemoryEventBroadcaster):
    def __init__(self) -> None:
        super().__init__()
        self.events = []

    async def publish(self, event) -> None:
        self.events.append(event)
        await super().publish(event)

    def updates(self) -> list[dict]:
        return [e.data for e in self.events if e.type is EventType.SESSION_UPDATED]


@pytest.fixture
def broadcaster():
    return RecordingBroadcaster()


@pytest.fixture
def forge(broadcaster):
    return build_forge_app(broadcaster=broadcaster)


def _put(client, session_id, body, headers=OWNER_HEADERS, suffix=""):
    return client.put(f"{PREFIX}/sessions/{session_id}{suffix}", json=body, headers=headers)


class TestRest:
    async def test_set_read_back_everywhere_and_broadcast(self, forge, broadcaster) -> None:
        session = await forge.session("lexi-trainer")
        url = f"{PREFIX}/sessions/{session.id}"
        assert forge.client.get(url, headers=OWNER_HEADERS).json()["display_name"] is None
        before = forge.client.get(url, headers=OWNER_HEADERS).json()["updated_at"]

        response = _put(forge.client, session.id, {"display_name": "  Trainer "})
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] == "Trainer"
        assert response.json()["name"] == "lexi-trainer"  # the handle is untouched

        record = forge.client.get(url, headers=OWNER_HEADERS).json()
        assert record["display_name"] == "Trainer"
        assert record["updated_at"] > before
        listed = forge.client.get(f"{PREFIX}/sessions", headers=OWNER_HEADERS).json()
        assert [i["display_name"] for i in listed if i["id"] == str(session.id)] == ["Trainer"]
        summary = forge.client.get(
            f"{PREFIX}/sessions", params={"fields": "summary"}, headers=OWNER_HEADERS
        ).json()
        assert [i["display_name"] for i in summary if i["id"] == str(session.id)] == ["Trainer"]

        [frame] = broadcaster.updates()
        assert frame["display_name"] == "Trainer"
        assert frame["id"] == str(session.id)

    @pytest.mark.parametrize("cleared", ["", "   ", None])
    async def test_empty_blank_or_null_clears(self, forge, broadcaster, cleared) -> None:
        session = await forge.session("s")
        _put(forge.client, session.id, {"display_name": "Health"})
        response = _put(forge.client, session.id, {"display_name": cleared})
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] is None
        assert (await forge.sessions.get(session.id)).display_name is None
        assert [f["display_name"] for f in broadcaster.updates()] == ["Health", None]

    async def test_same_name_again_changes_nothing(self, forge, broadcaster) -> None:
        session = await forge.session("s")
        _put(forge.client, session.id, {"display_name": "Trainer"})
        stamp = (await forge.sessions.get(session.id)).updated_at
        _put(forge.client, session.id, {"display_name": "Trainer"})
        assert (await forge.sessions.get(session.id)).updated_at == stamp
        assert len(broadcaster.updates()) == 1

    @pytest.mark.parametrize(
        ("value", "detail"),
        [
            ("x" * 41, "use at most 40"),
            ("Two\nlines", "control characters"),
            ("Nul\x00", "control characters"),
        ],
    )
    async def test_invalid_is_422_and_nothing_changes(
        self, forge, broadcaster, value, detail
    ) -> None:
        session = await forge.session("s")
        response = _put(forge.client, session.id, {"display_name": value, "model": "other"})
        assert response.status_code == 422
        assert detail in response.text
        stored = await forge.sessions.get(session.id)
        assert stored.display_name is None and stored.model == session.model
        assert broadcaster.updates() == []

    async def test_omitted_keeps_it_and_other_fields_update_alongside(
        self, forge, broadcaster
    ) -> None:
        session = await forge.session("s")
        _put(forge.client, session.id, {"display_name": "Trainer"})
        renamed = _put(forge.client, session.id, {"name": "lexi-trainer"})
        assert renamed.json()["display_name"] == "Trainer"
        assert renamed.json()["name"] == "lexi-trainer"
        both = _put(forge.client, session.id, {"name": "trainer-2", "display_name": "Coach"})
        assert both.status_code == 200, both.text
        assert (both.json()["name"], both.json()["display_name"]) == ("trainer-2", "Coach")
        stored = await forge.sessions.get(session.id)
        assert (stored.name, stored.display_name) == ("trainer-2", "Coach")
        assert broadcaster.updates()[-1]["display_name"] == "Coach"

    async def test_name_stays_rfc1123(self, forge) -> None:
        session = await forge.session("s")
        assert _put(forge.client, session.id, {"name": "Trainer"}).status_code == 422

    async def test_description_route_sets_it_too(self, forge) -> None:
        session = await forge.session("s")
        response = _put(forge.client, session.id, {"display_name": "Health"}, suffix="/description")
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] == "Health"
        refused = _put(forge.client, session.id, {"display_name": "a\nb"}, suffix="/description")
        assert refused.status_code == 422

    async def test_display_name_route(self, forge, broadcaster) -> None:
        session = await forge.session("s")
        response = _put(
            forge.client, session.id, {"display_name": "Trainer"}, suffix="/display-name"
        )
        assert response.status_code == 200, response.text
        assert response.json()["display_name"] == "Trainer"
        cleared = _put(forge.client, session.id, {"display_name": None}, suffix="/display-name")
        assert cleared.json()["display_name"] is None
        missing_key = _put(forge.client, session.id, {}, suffix="/display-name")
        assert missing_key.status_code == 422
        too_long = _put(
            forge.client, session.id, {"display_name": "x" * 41}, suffix="/display-name"
        )
        assert too_long.status_code == 422
        unknown = _put(forge.client, uuid.uuid4(), {"display_name": "x"}, suffix="/display-name")
        assert unknown.status_code == 404
        assert [f["display_name"] for f in broadcaster.updates()] == ["Trainer", None]

    async def test_unknown_session_is_404(self, forge) -> None:
        assert _put(forge.client, uuid.uuid4(), {"display_name": "x"}).status_code == 404

    def test_response_maps_it(self) -> None:
        assert SessionResponse.from_session(Session(name="s", display_name="T")).display_name == "T"
        assert SessionResponse.from_session(Session(name="t")).display_name is None


# ------------------------------------------------------------------------------ tokens


class TestSessionToken:
    async def _pair(self, forge, *grants):
        own = await forge.session("own")
        peer = await forge.session("peer")
        if grants:
            stored = await forge.sessions.get(own.id)
            config = {"forge_mcp": {"grants": list(grants)}}
            await forge.sessions.update(stored.model_copy(update={"workload_config": config}))
        return own, peer, (await forge.start(own)).token

    async def test_own_token_names_itself_through_description(self, forge) -> None:
        own, _, token = await self._pair(forge)
        response = _put(
            forge.client, own.id, {"display_name": "Trainer"}, bearer(token), "/description"
        )
        assert response.status_code == 200, response.text
        assert (await forge.sessions.get(own.id)).display_name == "Trainer"
        # The generic update stays closed to session tokens.
        generic = _put(forge.client, own.id, {"display_name": "X"}, bearer(token))
        assert generic.status_code == 403

    async def test_peer_needs_the_lifecycle_grant(self, forge) -> None:
        _, peer, token = await self._pair(forge)
        response = _put(
            forge.client, peer.id, {"display_name": "Health"}, bearer(token), "/display-name"
        )
        assert response.status_code == 403
        via_description = _put(
            forge.client, peer.id, {"display_name": "Health"}, bearer(token), "/description"
        )
        assert via_description.status_code == 403
        assert (await forge.sessions.get(peer.id)).display_name is None

    async def test_peer_with_the_lifecycle_grant(self, forge) -> None:
        own, peer, token = await self._pair(forge, "lifecycle")
        response = _put(
            forge.client, peer.id, {"display_name": "Health"}, bearer(token), "/display-name"
        )
        assert response.status_code == 200, response.text
        assert (await forge.sessions.get(peer.id)).display_name == "Health"
        itself = _put(forge.client, own.id, {"display_name": "Me"}, bearer(token), "/display-name")
        assert itself.status_code == 403


def _mcp(forge, token, name, arguments):
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = forge.client.post(
        f"{PREFIX}/mcp", json=message, headers={**JSON_RPC, **bearer(token)}
    )
    return response.json()["result"]


class TestForgeMcp:
    """Over the Forge-hosted MCP: each tool re-enters the REST allow-list."""

    async def _pair(self, forge, *grants):
        return await TestSessionToken()._pair(forge, *grants)

    async def test_describe_session_sets_and_clears_the_own_name(self, forge) -> None:
        own, _, token = await self._pair(forge)
        result = _mcp(forge, token, "describe_session", {"display_name": "Trainer"})
        assert result["isError"] is False, result
        assert result["structuredContent"]["display_name"] == "Trainer"
        assert (await forge.sessions.get(own.id)).display_name == "Trainer"
        cleared = _mcp(forge, token, "describe_session", {"display_name": ""})
        assert cleared["isError"] is False, cleared
        assert (await forge.sessions.get(own.id)).display_name is None

    async def test_peer_tool_without_the_grant(self, forge) -> None:
        _, peer, token = await self._pair(forge)
        result = _mcp(
            forge,
            token,
            "set_session_display_name",
            {"session_id": str(peer.id), "display_name": "Health"},
        )
        assert result["isError"] is True and "'lifecycle' grant" in result["content"][0]["text"]
        assert (await forge.sessions.get(peer.id)).display_name is None

    async def test_peer_tool_with_the_grant(self, forge) -> None:
        _, peer, token = await self._pair(forge, "lifecycle")
        result = _mcp(
            forge,
            token,
            "set_session_display_name",
            {"session_id": str(peer.id), "display_name": "Health"},
        )
        assert result["isError"] is False, result
        assert result["structuredContent"]["display_name"] == "Health"
        assert (await forge.sessions.get(peer.id)).display_name == "Health"


# ------------------------------------------------------------------------------ facade


class TestFacade:
    """Through the Guild facade, as the phone and the Mac write it."""

    async def test_put_through_the_facade(self, forge) -> None:
        from tests.test_niuu.test_rest_volundr import _client, _headers, _instance

        local = _instance(
            "local",
            base_url="embedded://local-forge",
            is_default=True,
            config={"transport": "embedded"},
        )
        facade = _client([local], embedded_forge_app=forge.app)
        created = facade.post(f"{PREFIX}/sessions", json={"name": "fleet"}, headers=_headers())
        assert created.status_code == 201, created.text
        assert created.json()["display_name"] is None
        session_id = created.json()["id"]
        url = f"{PREFIX}/sessions/{session_id}"

        renamed = facade.put(url, json={"display_name": "Trainer"}, headers=_headers())
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["display_name"] == "Trainer"
        assert facade.get(url, headers=_headers()).json()["display_name"] == "Trainer"

        peer = facade.put(f"{url}/display-name", json={"display_name": None}, headers=_headers())
        assert peer.status_code == 200, peer.text
        assert peer.json()["display_name"] is None
        refused = facade.put(url, json={"display_name": "x" * 41}, headers=_headers())
        assert refused.status_code == 422
