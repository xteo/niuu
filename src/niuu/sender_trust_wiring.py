"""Compose ``SenderTrust`` from ``sender_trust`` configuration (LEX-3153)."""

from __future__ import annotations

from niuu.config import SenderTrustConfig
from niuu.domain.services.sender_trust import SenderTrust, build_sender_trust
from niuu.ports.peer_identity import PeerIdentityPort
from niuu.utils import import_class


def sender_trust_from_config(config: SenderTrustConfig) -> SenderTrust:
    """Build sender trust; misconfiguration raises at startup, never degrades."""
    peer_identity: PeerIdentityPort | None = None
    if config.mode != "off":
        adapter_cls = import_class(config.peer_identity.adapter)
        peer_identity = adapter_cls(**config.peer_identity.kwargs)
    return build_sender_trust(
        mode=config.mode,
        owner_logins=list(config.owner_logins),
        local_token_file=config.local_token_file,
        peer_identity=peer_identity,
    )
