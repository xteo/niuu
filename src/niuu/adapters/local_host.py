"""Whether a host name or address is this machine (LEX-3153).

Forge presents its per-process sender-trust credential only on hops to itself: a
session proxy reached at a loopback address or at one of this host's own addresses
(the tailnet origin a local session's ``chat_endpoint`` names). Any other
destination (a gateway, a pod, another node) never receives it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket


async def is_this_host(host: str | None) -> bool:
    """``True`` when every address *host* resolves to belongs to this machine.

    A name that does not resolve, or that resolves to any address this machine does
    not hold, is not this host: the caller then sends no credential, and the hop is
    judged like any unidentified one (fail closed).
    """
    if not host:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return False
    addresses = {(family, info[0]) for family, _, _, _, info in infos}
    if not addresses:
        return False
    return all(_held_here(family, address) for family, address in addresses)


def _held_here(family: int, address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if parsed.is_loopback:
        return True
    # Binding succeeds only for an address assigned to one of this host's interfaces.
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind((address, 0))
        except OSError:
            return False
    return True
