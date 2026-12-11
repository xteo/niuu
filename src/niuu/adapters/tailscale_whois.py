"""Peer identity from the local tailscaled LocalAPI ``whois`` (LEX-3153)."""

from __future__ import annotations

from typing import Any

import httpx

from niuu.ports.peer_identity import PeerIdentity, PeerIdentityError, PeerIdentityPort

# tailscaled answers LocalAPI requests on its unix socket for any Host; this is the
# name its own CLI uses.
_LOCALAPI_BASE_URL = "http://local-tailscaled.sock"
_WHOIS_PATH = "/localapi/v0/whois"


class TailscaleLocalApiWhois(PeerIdentityPort):
    """Ask this host's tailscaled who owns a peer address.

    A 404 is tailscaled's answer that the address is no node of the tailnet. Any
    other failure (socket missing, timeout, a 5xx, a body without a login) raises
    ``PeerIdentityError``: an unanswered whois is never "not a tailnet peer".
    """

    def __init__(self, *, socket_path: str, timeout_seconds: float, **_extra: object) -> None:
        if not socket_path:
            raise ValueError("sender_trust.peer_identity.kwargs.socket_path is required")
        if timeout_seconds <= 0:
            raise ValueError("sender_trust.peer_identity.kwargs.timeout_seconds must be positive")
        self._socket_path = socket_path
        self._timeout_seconds = timeout_seconds

    async def whois(self, address: str) -> PeerIdentity | None:
        transport = httpx.AsyncHTTPTransport(uds=self._socket_path)
        try:
            async with httpx.AsyncClient(
                transport=transport,
                base_url=_LOCALAPI_BASE_URL,
                timeout=self._timeout_seconds,
            ) as client:
                response = await client.get(_WHOIS_PATH, params={"addr": address})
        except httpx.HTTPError as exc:
            raise PeerIdentityError(
                f"tailscaled whois for {address} failed at {self._socket_path}: {exc!r}"
            ) from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise PeerIdentityError(
                f"tailscaled whois for {address} answered {response.status_code}: "
                f"{response.text.strip()}"
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise PeerIdentityError(
                f"tailscaled whois for {address} answered 200 with a body that is not JSON"
            ) from exc
        return _identity_from(address, body)


def _identity_from(address: str, body: Any) -> PeerIdentity:
    node = body.get("Node") if isinstance(body, dict) else None
    profile = body.get("UserProfile") if isinstance(body, dict) else None
    login = profile.get("LoginName") if isinstance(profile, dict) else None
    if not isinstance(node, dict) or not isinstance(login, str) or not login:
        raise PeerIdentityError(f"tailscaled whois for {address} named no node and login")
    tags = node.get("Tags") or []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise PeerIdentityError(f"tailscaled whois for {address} returned malformed tags")
    name = node.get("Name") if isinstance(node.get("Name"), str) else ""
    return PeerIdentity(login=login, tags=tuple(tags), node=name.rstrip("."))
