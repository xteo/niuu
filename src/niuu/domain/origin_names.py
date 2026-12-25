"""Host names and pages as an origin check compares them: exactly, never by a part."""

from __future__ import annotations

import json
import re
from ipaddress import IPv6Address, ip_address

#: One label of a name; container names may carry an underscore.
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?"
_HOST = re.compile(
    rf"(?P<name>\[[0-9a-f:.]+\]|{_LABEL}(?:\.{_LABEL})*)\.?(?::(?P<port>[0-9]{{1,5}}))?",
    re.ASCII | re.IGNORECASE,
)
_PAGE = re.compile(r"(?P<scheme>https?)://(?P<rest>[^/?#@\\\s]+)", re.ASCII | re.IGNORECASE)
_LAST_PORT = 65535
_DEFAULT_PORTS = {"http": 80, "https": 443}


def split_host(value: str) -> tuple[str, int | None] | None:
    """The name and port of a ``Host`` value, or ``None`` when it isn't one.

    The name comes back in lower case without a final dot, an IPv6 address in its
    short form and in brackets.
    """
    found = _HOST.fullmatch(value)
    if found is None:
        return None
    port = int(found["port"]) if found["port"] else None
    if port is not None and port > _LAST_PORT:
        return None
    name = found["name"].lower()
    if not name.startswith("["):
        return name, port
    try:
        return f"[{IPv6Address(name[1:-1])}]", port
    except ValueError:
        return None


def address_name(address: str) -> str:
    """An address as a ``Host`` header writes it; any other text only in lower case."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return address.lower()
    parsed = getattr(parsed, "ipv4_mapped", None) or parsed
    return f"[{parsed}]" if parsed.version == 6 else str(parsed)


def page_at(scheme: str, name: str, port: int | None) -> str:
    """The origin a browser sends for a page; the scheme's usual port isn't in it."""
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{name}"
    return f"{scheme}://{name}:{port}"


def read_page(value: str) -> str | None:
    """``https://name[:port]`` as a browser would send it, or ``None``."""
    found = _PAGE.fullmatch(value)
    host = split_host(found["rest"]) if found else None
    if found is None or host is None:
        return None
    return page_at(found["scheme"].lower(), *host)


def read_own_names(raw: object) -> list[str] | None:
    """The entries of the setting that adds names and pages, or ``None`` when one is broken.

    *raw* is a list, or a text with commas (or a JSON list) from the environment. An
    entry is ``name`` or ``https://name[:port]``, as copied from a browser too: with a
    slash at its end.
    """
    entries = _entries(raw)
    if entries is None:
        return None
    result: list[str] = []
    for entry in entries:
        page = read_page(entry.removesuffix("/"))
        host = split_host(entry)
        if page is not None:
            result.append(page)
        elif host is not None and host[1] is None:
            result.append(host[0])
        else:
            return None
    return result


def _entries(raw: object) -> list[str] | None:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text.startswith('["'):
            return [entry.strip() for entry in text.split(",") if entry.strip()]
        try:
            raw = json.loads(text)
        except ValueError:
            return None
    if not isinstance(raw, list | tuple) or not all(isinstance(entry, str) for entry in raw):
        return None
    return [entry.strip() for entry in raw]
