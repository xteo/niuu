"""Whether a message may be recorded as the owner's: by where it came from (LEX-3153).

A message recorded as the owner's (``user``, or ``voice_call``: the owner speaking)
is shown as the owner's own and reaches the model unheaded. On a Forge whose
identity is the development allow-all one, the request itself proves nothing:
anyone who can reach the port is the owner. Sender trust attributes a human sender
only to an identified source:

* ``owner_device`` — a tailnet peer whose whois login is one of
  ``sender_trust.owner_logins`` and that carries no tag (the owner's own devices);
* ``local_token`` — a caller on this host (loopback, or one of this host's own
  addresses) presenting the token in ``sender_trust.local_token_file``.

Every other source is unidentified: ``local_no_token``, ``tailnet_other_login``,
``tailnet_tagged``, ``lan`` (a private address no tailnet node has) and
``no_whois`` (any other address). In ``enforce`` mode the entry point demotes or
refuses such a message; in ``log`` mode it changes nothing and logs one line per
message ``enforce`` would demote, so the live senders can be listed first.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from niuu.domain.message_sender import SenderError, is_human, unknown_sender
from niuu.ports.peer_identity import PeerIdentityError, PeerIdentityPort

logger = logging.getLogger(__name__)

#: The header a caller on this host presents the local sender token in.
SENDER_TOKEN_HEADER = "x-forge-sender-token"
#: Stamped by the session proxy on the broker leg; a client copy is always dropped.
#: ``log`` or ``demote``, absent when the source is identified or trust is off.
SENDER_TRUST_HEADER = "x-niuu-sender-trust"
#: ``<source> <peer>`` for the broker's log line, stamped with ``SENDER_TRUST_HEADER``.
SENDER_SOURCE_HEADER = "x-niuu-sender-source"
#: Headers by which a hop names an earlier client. A request carrying one was relayed
#: by a proxy, and uvicorn rewrites the peer from them for loopback hops: such a
#: request is a local caller, never the device the header names.
FORWARDING_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")

SenderTrustMode = Literal["off", "log", "enforce"]


class SenderSource(StrEnum):
    OWNER_DEVICE = "owner_device"
    LOCAL_TOKEN = "local_token"
    FORGE_INTERNAL = "forge_internal"
    LOCAL_NO_TOKEN = "local_no_token"
    FORWARDED = "forwarded"
    TAILNET_OTHER_LOGIN = "tailnet_other_login"
    TAILNET_TAGGED = "tailnet_tagged"
    LAN = "lan"
    NO_WHOIS = "no_whois"
    WHOIS_UNANSWERED = "whois_unanswered"


_IDENTIFIED = frozenset(
    {SenderSource.OWNER_DEVICE, SenderSource.LOCAL_TOKEN, SenderSource.FORGE_INTERNAL}
)


@dataclass(frozen=True)
class SourceVerdict:
    """Where a request came from: its class and the login or address behind it."""

    source: SenderSource
    peer: str

    @property
    def identified(self) -> bool:
        return self.source in _IDENTIFIED

    def describe(self) -> str:
        return f"{self.source.value} {self.peer}"


class SenderTrustConfigError(ValueError):
    """Sender trust is configured in a way it can never honour; fatal at startup."""


def read_local_token(path: str) -> str:
    """Read the local sender token; the file must be private to this user.

    Fatal when the file is missing, empty, or readable by group or others: a token
    others can read identifies nobody.
    """
    token_path = Path(path).expanduser()
    try:
        info = token_path.stat()
    except FileNotFoundError as exc:
        raise SenderTrustConfigError(
            f"sender_trust.local_token_file {token_path} does not exist; create it "
            "(mode 600) or leave local_token_file empty so no local caller is identified"
        ) from exc
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise SenderTrustConfigError(
            f"sender_trust.local_token_file {token_path} is readable by group or others; "
            "chmod 600 it"
        )
    if info.st_uid != os.getuid():
        raise SenderTrustConfigError(
            f"sender_trust.local_token_file {token_path} is not owned by this user"
        )
    token = token_path.read_text(encoding="utf-8").strip()
    if not token:
        raise SenderTrustConfigError(f"sender_trust.local_token_file {token_path} is empty")
    return token


def _address(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    try:
        parsed = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


# Local-network ranges: RFC 1918, link-local and IPv6 unique-local / link-local.
_LAN_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
)


def presented_source(headers: Mapping[str, str]) -> tuple[str | None, bool]:
    """The token a request presents, and whether a proxy relayed it (forwarding headers).

    ``headers`` must look names up case-insensitively, or hold lower-case names.
    """
    forwarded = any(headers.get(name) is not None for name in FORWARDING_HEADERS)
    return headers.get(SENDER_TOKEN_HEADER), forwarded


def _is_lan(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(address in network for network in _LAN_NETWORKS)


class SenderTrust:
    """Classify a request's source and decide whether a human sender may stand."""

    def __init__(
        self,
        *,
        mode: SenderTrustMode,
        owner_logins: list[str] | tuple[str, ...] | frozenset[str] = (),
        local_token: str | None = None,
        peer_identity: PeerIdentityPort | None = None,
    ) -> None:
        if mode not in ("off", "log", "enforce"):
            raise SenderTrustConfigError(
                f"sender_trust.mode must be off, log or enforce, not {mode!r}"
            )
        logins = frozenset(login.strip().lower() for login in owner_logins if login.strip())
        if mode != "off" and not logins:
            raise SenderTrustConfigError(
                f"sender_trust.mode is {mode} but sender_trust.owner_logins is empty: no device "
                "could ever send as the owner; name the owner's tailnet login(s)"
            )
        if mode != "off" and peer_identity is None:
            raise SenderTrustConfigError(
                f"sender_trust.mode is {mode} but no sender_trust.peer_identity adapter is set"
            )
        self._mode: SenderTrustMode = mode
        self._owner_logins = logins
        self._local_token = local_token
        self._peer_identity = peer_identity
        # Forge's own hop to a session (it delivers a message it already checked
        # over the session proxy) presents this, so the proxy does not judge Forge
        # as the original caller. Per process, never stored, never logged.
        self._internal_token = secrets.token_urlsafe(32) if mode != "off" else None

    @property
    def internal_token(self) -> str | None:
        """The credential Forge's own delivery hop presents; ``None`` when trust is off."""
        return self._internal_token

    @property
    def mode(self) -> SenderTrustMode:
        return self._mode

    @property
    def active(self) -> bool:
        return self._mode != "off"

    async def classify(
        self,
        *,
        peer_host: str | None,
        server_host: str | None,
        presented_token: str | None,
        forwarded: bool = False,
    ) -> SourceVerdict:
        """The source class of one request. Raises ``PeerIdentityError`` unanswered.

        Locality comes from the socket peer: a loopback address, or this host's own
        address (the address the request was accepted on), which only a process on
        this host can connect from.

        ``forwarded``: the request carries a forwarding header, so a proxy relayed
        it (or the client claims one did). Its own device is unknowable: it is
        identified only by the local token, presented through a proxy on this host.
        Forge's internal credential is never accepted on it (Forge's own hop sends
        no forwarding header), nor any token from a peer that is not local.
        """
        peer = _address(peer_host)
        local = peer is not None and (peer.is_loopback or peer == _address(server_host))
        if forwarded:
            label = f"via {peer_host or 'no-address'}"
            if local and self._is_local_token(presented_token):
                return SourceVerdict(SenderSource.LOCAL_TOKEN, label)
            return SourceVerdict(SenderSource.FORWARDED, label)
        if peer is None:
            return SourceVerdict(SenderSource.NO_WHOIS, peer_host or "no-address")
        if local:
            return self._local_source(str(peer), presented_token)
        if self._peer_identity is None:
            raise SenderTrustConfigError("sender_trust has no peer_identity adapter to ask")
        identity = await self._peer_identity.whois(str(peer))
        if identity is None:
            source = SenderSource.LAN if _is_lan(peer) else SenderSource.NO_WHOIS
            return SourceVerdict(source, str(peer))
        who = f"{identity.login} {identity.node} {peer}"
        if identity.tags:
            return SourceVerdict(SenderSource.TAILNET_TAGGED, f"{','.join(identity.tags)} {who}")
        if identity.login.lower() not in self._owner_logins:
            return SourceVerdict(SenderSource.TAILNET_OTHER_LOGIN, who)
        return SourceVerdict(SenderSource.OWNER_DEVICE, who)

    def _is_local_token(self, presented_token: str | None) -> bool:
        return (
            presented_token is not None
            and self._local_token is not None
            and _same(presented_token, self._local_token)
        )

    def _local_source(self, peer: str, presented_token: str | None) -> SourceVerdict:
        if self._is_local_token(presented_token):
            return SourceVerdict(SenderSource.LOCAL_TOKEN, peer)
        internal = self._internal_token
        if (
            presented_token is not None
            and internal is not None
            and _same(presented_token, internal)
        ):
            return SourceVerdict(SenderSource.FORGE_INTERNAL, peer)
        return SourceVerdict(SenderSource.LOCAL_NO_TOKEN, peer)

    async def verdict_for(
        self,
        *,
        peer_host: str | None,
        server_host: str | None,
        presented_token: str | None,
        forwarded: bool = False,
    ) -> SourceVerdict | None:
        """The verdict when the source is unidentified and trust is active, else ``None``.

        ``None`` means a human sender may stand (trust off, or an identified source).
        A whois that cannot answer is an unidentified source (``whois_unanswered``):
        the connection stays usable and only its owner attribution is withheld.
        """
        if not self.active:
            return None
        try:
            verdict = await self.classify(
                peer_host=peer_host,
                server_host=server_host,
                presented_token=presented_token,
                forwarded=forwarded,
            )
        except Exception as exc:  # noqa: BLE001 - any whois failure withholds the owner, never 500
            # Fail closed and loud: the source is unidentified (enforce withholds the
            # owner; log changes nothing), and an unexpected error keeps its traceback.
            logger.error(
                "sender_trust %s: whois could not classify %s (%s: %s); its human senders "
                "are treated as unidentified until whois answers",
                self._mode,
                peer_host,
                type(exc).__name__,
                exc,
                exc_info=not isinstance(exc, PeerIdentityError),
            )
            return SourceVerdict(SenderSource.WHOIS_UNANSWERED, peer_host or "no-address")
        if verdict.identified:
            return None
        return verdict

    def note(self, verdict: SourceVerdict, *, path: str, sender_kind: str) -> bool:
        """Log one line for an unidentified human sender; ``True`` when enforce acts on it.

        In ``log`` mode nothing changes and the line names what ``enforce`` would do.
        """
        if self._mode == "enforce":
            logger.warning(
                "sender_trust enforce: %s sender from an unidentified source "
                "(source=%s peer=%s path=%s)",
                sender_kind,
                verdict.source.value,
                verdict.peer,
                path,
            )
            return True
        logger.warning(
            "sender_trust log: enforce would not record this %s sender as the owner "
            "(source=%s peer=%s path=%s)",
            sender_kind,
            verdict.source.value,
            verdict.peer,
            path,
        )
        return False

    def broker_headers(self, verdict: SourceVerdict | None) -> dict[str, str]:
        """Headers the session proxy stamps on the broker leg for this verdict."""
        if verdict is None:
            return {}
        action = "demote" if self._mode == "enforce" else "log"
        return {SENDER_TRUST_HEADER: action, SENDER_SOURCE_HEADER: verdict.describe()}


def _same(presented: str, expected: str) -> bool:
    return hmac.compare_digest(presented.encode(), expected.encode())


def build_sender_trust(
    *,
    mode: SenderTrustMode,
    owner_logins: list[str],
    local_token_file: str,
    peer_identity: PeerIdentityPort | None,
) -> SenderTrust:
    """Compose sender trust from its configuration (``sender_trust``)."""
    token = read_local_token(local_token_file) if mode != "off" and local_token_file else None
    return SenderTrust(
        mode=mode,
        owner_logins=owner_logins,
        local_token=token,
        peer_identity=peer_identity if mode != "off" else None,
    )


def sender_trust_stamp(headers: Mapping[str, str]) -> tuple[str, str] | None:
    """Read the session proxy's stamp from a broker-leg request's headers.

    ``None`` when there is no stamp. A stamp that is neither ``log`` nor ``demote``
    is read as ``demote``: it can only come from a caller dialling the broker
    directly, and a stamp never widens trust.
    """
    action = headers.get(SENDER_TRUST_HEADER)
    if action is None:
        return None
    source = headers.get(SENDER_SOURCE_HEADER) or "unknown"
    return (action if action in ("log", "demote") else "demote", source)


def judge_stamped_sender(
    stamp: tuple[str, str] | None,
    sender: dict[str, Any],
    *,
    explicit: bool,
    path: str,
) -> dict[str, Any]:
    """Apply a proxy stamp to the sender of one message (the broker's side).

    A non-human sender, or no stamp, passes unchanged. ``log``: one log line, no
    change. ``demote``: a sender the client named raises ``SenderError``; one only
    inferred from its request id becomes the unidentified sender.
    """
    if stamp is None or not is_human(sender):
        return sender
    action, source = stamp
    kind = sender.get("sub_kind") or "user"
    if action == "log":
        logger.warning(
            "sender_trust log: enforce would not record this %s sender as the owner "
            "(source=%s path=%s)",
            kind,
            source,
            path,
        )
        return sender
    logger.warning(
        "sender_trust enforce: %s sender from an unidentified source (source=%s path=%s)",
        kind,
        source,
        path,
    )
    if explicit:
        raise SenderError(
            "only the owner's own tailnet devices, or a caller on this host presenting "
            f"the {SENDER_TOKEN_HEADER} token, may send as the owner "
            f"(this connection: {source.split(' ', 1)[0]})"
        )
    return unknown_sender()
