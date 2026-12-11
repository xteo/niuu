"""Forge's own HTTP relays keep the sender Forge judged at its entry (LEX-3153 r2).

End to end, under real uvicorn: Forge's REST router and session proxy on one
server, a fake broker on another that applies the proxy's stamp the way the real
broker does (403 under ``demote``). Requests come from 127.0.0.1.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from niuu.domain.message_sender import SenderError, user_sender
from niuu.domain.services.sender_trust import (
    SENDER_TRUST_HEADER,
    SenderTrust,
    judge_stamped_sender,
    sender_trust_stamp,
)
from niuu.ports.peer_identity import PeerIdentityPort
from niuu.server_config import uvicorn_config
from niuu.session_proxy import SkuldPortRegistry, register_session_proxy_routes
from tests.conftest import (
    InMemorySessionRepository,
    MockPodManager,
    make_session_participant_service,
)
from tests.support.live_uvicorn import serving
from volundr.adapters.inbound.rest import create_router
from volundr.adapters.outbound.skuld_room import SkuldRoomAdapter
from volundr.domain.models import GitSource, Principal, Session, SessionStatus
from volundr.domain.services.session import SessionService

TOKEN = "local-token-value"
OWNER = Principal(user_id="dev-user", email="dev@example.com", tenant_id="default", roles=[])


class _NoTailnet(PeerIdentityPort):
    async def whois(self, address: str):
        return None


async def _allow(session_id, user_id, tenant_id, roles) -> bool:
    return True


def _broker(received: list[dict]) -> FastAPI:
    """A broker leg that refuses a ``demote``-stamped owner turn, as broker_api does."""
    broker = FastAPI()

    def _check(request: Request, path: str) -> None:
        try:
            judge_stamped_sender(
                sender_trust_stamp(request.headers), user_sender(), explicit=True, path=path
            )
        except SenderError as exc:
            raise HTTPException(403, str(exc)) from exc

    @broker.post("/api/help/requests/{request_id}/answer")
    async def answer(request: Request, request_id: str) -> dict:
        _check(request, "help/answer")
        received.append({"path": "help", "stamp": request.headers.get(SENDER_TRUST_HEADER)})
        return {"status": "answered", "message_id": "m-1"}

    @broker.post("/api/room/message")
    async def room(request: Request) -> dict:
        _check(request, "room/message")
        received.append({"path": "room", "stamp": request.headers.get(SENDER_TRUST_HEADER)})
        return {"status": "ok"}

    return broker


class _Stack:
    def __init__(self, repository, trust, forge_port, session, received) -> None:
        self.received = received
        self.repository = repository
        self.trust = trust
        self.forge_port = forge_port
        self.session = session


@pytest.fixture
async def stack(tmp_path):
    repository = InMemorySessionRepository()
    service = SessionService(repository, MockPodManager())
    trust = SenderTrust(
        mode="enforce",
        owner_logins=["owner@example.com"],
        local_token=TOKEN,
        peer_identity=_NoTailnet(),
    )
    registry = SkuldPortRegistry(state_file=tmp_path / "forge-state.json", dev_identity=True)
    registry.set_ownership_guard(_allow)
    registry.set_sender_trust(trust)
    forge = FastAPI()
    register_session_proxy_routes(forge, registry)
    forge.include_router(
        create_router(
            service,
            session_participant_service=make_session_participant_service(service),
            sender_trust=trust,
        )
    )
    received: list[dict] = []
    with patch(
        "volundr.adapters.inbound.rest.extract_principal", new=AsyncMock(return_value=OWNER)
    ):
        async with serving(uvicorn_config(_broker(received), host="127.0.0.1", port=0)) as bport:
            async with serving(uvicorn_config(forge, host="127.0.0.1", port=0)) as fport:
                session = Session(
                    id=uuid4(),
                    name="target",
                    model="claude-sonnet-4",
                    source=GitSource(repo="https://github.com/org/repo", branch="main"),
                    status=SessionStatus.RUNNING,
                )
                session.chat_endpoint = f"ws://127.0.0.1:{fport}/s/{session.id}/session"
                await repository.create(session)
                registry.register(str(session.id), bport)
                yield _Stack(repository, trust, fport, session, received)


async def _answer(stack, headers: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient() as client:
        return await client.post(
            f"http://127.0.0.1:{stack.forge_port}/api/v1/forge/sessions/"
            f"{stack.session.id}/help/requests/req-1/answer",
            json={"answer": "yes"},
            headers=headers or {},
        )


async def test_an_identified_owners_help_answer_reaches_the_broker_under_enforce(stack):
    response = await _answer(stack, {"x-forge-sender-token": TOKEN})

    assert response.status_code == 200, response.text
    assert stack.received == [{"path": "help", "stamp": None}]


async def test_an_unidentified_help_answer_is_refused_where_it_enters_forge(stack):
    response = await _answer(stack)

    assert response.status_code == 403
    assert "local_no_token" in response.json()["detail"]["message"]
    assert stack.received == []


async def test_the_room_relay_keeps_its_sender_through_the_proxy(stack):
    adapter = SkuldRoomAdapter(stack.repository, internal_credential=stack.trust.internal_token)

    await adapter.send_room_message(stack.session.id, "from telegram", source="telegram")

    assert stack.received == [{"path": "room", "stamp": None}]


async def test_without_forges_credential_the_room_relay_is_refused(stack):
    adapter = SkuldRoomAdapter(stack.repository)

    with pytest.raises(httpx.HTTPStatusError) as refused:
        await adapter.send_room_message(stack.session.id, "from telegram", source="telegram")

    assert refused.value.response.status_code == 403
    assert stack.received == []
