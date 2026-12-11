"""Who is behind a network peer address: the port sender trust asks (LEX-3153)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class PeerIdentity:
    """A peer the overlay network vouches for.

    ``login`` is the login of the user who owns the node (a tagged node's owner is
    the tag, not a person); ``tags`` are the node's ACL tags, empty for a device a
    user owns; ``node`` is the node's name, for log lines.
    """

    login: str
    tags: tuple[str, ...]
    node: str


class PeerIdentityError(RuntimeError):
    """The identity service could not answer; never read as "no such peer"."""


class PeerIdentityPort(ABC):
    """Resolve a peer address to the identity the network vouches for."""

    @abstractmethod
    async def whois(self, address: str) -> PeerIdentity | None:
        """The identity behind ``address``, or ``None`` when it is not a known peer.

        ``None`` is an answer (the address belongs to no node of the network);
        a service that cannot answer raises ``PeerIdentityError``.
        """
