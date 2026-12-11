"""The configured sender trust reaches both of its consumers (LEX-3153 r1, L2)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from niuu.config import DynamicAdapterConfig, SenderTrustConfig
from niuu.ports.peer_identity import PeerIdentity, PeerIdentityPort
from volundr.adapters.inbound import rest
from volundr.config import Settings
from volundr.main import create_app


class FakeWhois(PeerIdentityPort):
    """Built by the composition root from ``sender_trust.peer_identity``."""

    def __init__(self, *, marker: str) -> None:
        self.marker = marker

    async def whois(self, address: str) -> PeerIdentity | None:
        return None


def test_main_wires_one_configured_sender_trust_into_the_router_and_the_proxy(
    monkeypatch,
) -> None:
    # The lifespan runs on a mocked pool; the outbox loop has its own tests.
    monkeypatch.setenv("NOTIFICATIONS__DISPATCHER__ENABLED", "false")
    settings = Settings(
        sender_trust=SenderTrustConfig(
            mode="log",
            owner_logins=["owner@example.com"],
            local_token_file="",
            peer_identity=DynamicAdapterConfig(
                adapter=f"{__name__}.FakeWhois", kwargs={"marker": "wired"}
            ),
        )
    )
    mock_pool = AsyncMock()
    mock_pool.get_max_size = MagicMock(return_value=10)

    @asynccontextmanager
    async def _mock_db_pool(_config):
        yield mock_pool

    router_trust: list = []
    real_create_router = rest.create_router

    def _recording_create_router(*args, **kwargs):
        router_trust.append(kwargs.get("sender_trust"))
        return real_create_router(*args, **kwargs)

    with (
        patch("volundr.main._bootstrap_startup_schema", new=AsyncMock()),
        patch("volundr.main.database_pool", _mock_db_pool),
        patch("volundr.main.create_router", side_effect=_recording_create_router),
        patch("volundr.main.seed_development_identity", new=AsyncMock()),
        patch(
            "volundr.adapters.outbound.bifrost_catalog_http.HttpBifrostCatalogAdapter.list_models",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "volundr.domain.services.tenant.TenantService.ensure_default_tenant",
            new=AsyncMock(),
        ),
        patch(
            "volundr.domain.services.session.SessionService.reconcile_provisioning_sessions",
            new=AsyncMock(),
        ),
        patch(
            "volundr.domain.services.session.SessionService.reconcile_active_sessions",
            new=AsyncMock(return_value=0),
        ),
    ):
        app = create_app(settings)
        with TestClient(app):
            proxy_trust = app.state.session_proxy_registry.sender_trust

    assert len(router_trust) == 1
    assert router_trust[0] is proxy_trust
    assert proxy_trust.mode == "log"
    assert proxy_trust._peer_identity.marker == "wired"
