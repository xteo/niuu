"""Which destinations count as this machine for Forge's credential (LEX-3153 r2)."""

from __future__ import annotations

import socket

import pytest

from niuu.adapters.local_host import is_this_host


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "127.0.0.2"])
async def test_loopback_is_this_host(host):
    assert await is_this_host(host) is True


@pytest.mark.parametrize(
    "host", ["203.0.113.9", "198.51.100.7", "2001:db8::1", "", None, "nope.invalid"]
)
async def test_other_or_unresolvable_destinations_are_not(host):
    assert await is_this_host(host) is False


async def test_a_name_with_any_address_elsewhere_is_not_this_host(monkeypatch):
    async def resolve(self, host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 0)),
        ]

    monkeypatch.setattr("asyncio.unix_events._UnixSelectorEventLoop.getaddrinfo", resolve)

    assert await is_this_host("split.example") is False


async def test_an_address_this_host_holds_is_this_host():
    # The address a UDP socket routes from is one of this host's own.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("198.51.100.7", 9))
        own = probe.getsockname()[0]

    assert await is_this_host(own) is True
