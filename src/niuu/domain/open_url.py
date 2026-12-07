"""Shared contract for a session asking the user's device to open a link (LEX-3032/3033).

A session runs ``open-url <url> --reason "…"``; its Skuld broker validates the URL,
records an ``open_url`` tool_use turn (the card every client renders) and, once the
user's device opens or declines it, or it expires, a ``tool_result`` turn answering
that tool_use. The Lexi app posts the outcome through Forge
(``POST /sessions/{id}/open-url/{request_id}/result``). The limits below are wire
contract shared by the broker, Forge and the apps, not tunables.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

#: The ``tool_use`` name of the card and the turn metadata flag that marks its turns.
OPEN_URL_TOOL_NAME = "open_url"
OPEN_URL_METADATA_KEY = "open_url"
#: The longest URL a session may ask to open, before and after normalisation.
MAX_OPEN_URL_CHARS = 2048
#: The longest reason, counted after whitespace is collapsed.
MAX_OPEN_URL_REASON_CHARS = 280
#: The longest device name the app may report with a result.
MAX_DEVICE_NAME_CHARS = 120
#: A request id: ``ou_`` and 32 hex digits from a CSPRNG (unguessable, like ``pf_``).
OPEN_URL_REQUEST_ID_PATTERN = r"^ou_[0-9a-f]{32}$"
OPEN_URL_REQUEST_ID_RE = re.compile(OPEN_URL_REQUEST_ID_PATTERN)
ALLOWED_SCHEMES = frozenset({"http", "https"})


class OpenUrlStatus(StrEnum):
    PENDING = "pending"
    OPENED = "opened"
    DECLINED = "declined"
    EXPIRED = "expired"


#: What the app may report: it opened the link, or the user declined it.
OUTCOMES = frozenset({OpenUrlStatus.OPENED.value, OpenUrlStatus.DECLINED.value})
DEVICES = frozenset({"iphone", "mac", "ipad"})


class RefusalCode(StrEnum):
    """Why a request was refused (the ``code`` of a 400)."""

    SCHEME = "scheme"
    USERINFO = "userinfo"
    LENGTH = "length"
    HOST = "host"
    CHARS = "chars"
    REASON = "reason"
    TTL = "ttl"
    WAIT = "wait"
    OUTCOME = "outcome"
    DEVICE = "device"


class OpenUrlRefusedError(ValueError):
    """A request or result the contract refuses; ``code`` is a :class:`RefusalCode`."""

    def __init__(self, code: RefusalCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class NormalizedUrl:
    """A URL accepted for opening: the stored ASCII form and what to show and log."""

    url: str
    scheme: str
    host: str
    display_host: str


def _forbidden_char(char: str) -> bool:
    # Whitespace, C0/C1 controls, format characters (zero-width, bidi overrides that
    # can disguise a host) and line/paragraph separators.
    return char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}


def _ascii_escape(text: str) -> str:
    """Percent-encode every non-ASCII character (UTF-8); ASCII is kept as written."""
    return "".join(char if ord(char) < 128 else quote(char, safe="") for char in text)


def _ascii_host(host: str) -> str:
    if host.isascii():
        return host.lower()
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise OpenUrlRefusedError(RefusalCode.HOST, "the host is not a valid domain name") from None


def _display_host(ascii_host: str) -> str:
    try:
        return ascii_host.encode("ascii").decode("idna")
    except UnicodeError:
        # A label that is punycode-shaped but not valid IDNA: show it as written.
        return ascii_host


def normalize_open_url(raw: Any) -> NormalizedUrl:
    """Validate a URL to open and return its normalised ASCII form.

    Raises :class:`OpenUrlRefusedError` with a :class:`RefusalCode`; the message never
    repeats the URL, which can hold tokens.
    """
    if not isinstance(raw, str) or not raw:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url is required")
    if len(raw) > MAX_OPEN_URL_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.LENGTH, f"url is longer than {MAX_OPEN_URL_CHARS} characters"
        )
    if any(_forbidden_char(char) for char in raw):
        raise OpenUrlRefusedError(
            RefusalCode.CHARS, "url contains whitespace or control characters; encode them"
        )
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url could not be parsed") from None
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise OpenUrlRefusedError(RefusalCode.SCHEME, "only http and https URLs can be opened")
    if "@" in parts.netloc:
        raise OpenUrlRefusedError(
            RefusalCode.USERINFO, "url must not carry user:password@; never put credentials in it"
        )
    try:
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url has an invalid host or port") from None
    if not hostname:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url has no host")
    if ":" in hostname:  # an IPv6 literal: ASCII by construction
        ascii_host = hostname.lower()
        netloc_host = f"[{ascii_host}]"
        display = ascii_host
    else:
        ascii_host = _ascii_host(hostname)
        netloc_host = ascii_host
        display = _display_host(ascii_host)
    netloc = netloc_host if port is None else f"{netloc_host}:{port}"
    url = urlunsplit(
        (
            scheme,
            netloc,
            _ascii_escape(parts.path),
            _ascii_escape(parts.query),
            _ascii_escape(parts.fragment),
        )
    )
    if len(url) > MAX_OPEN_URL_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.LENGTH,
            f"url is longer than {MAX_OPEN_URL_CHARS} characters once encoded",
        )
    return NormalizedUrl(url=url, scheme=scheme, host=ascii_host, display_host=display)


def normalize_reason(raw: Any) -> str:
    """The reason as plain one-line text, at most :data:`MAX_OPEN_URL_REASON_CHARS`."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise OpenUrlRefusedError(RefusalCode.REASON, "reason must be text")
    reason = " ".join(raw.split())
    if any(unicodedata.category(char) in {"Cc", "Cf"} for char in reason):
        raise OpenUrlRefusedError(RefusalCode.REASON, "reason must be plain text")
    if len(reason) > MAX_OPEN_URL_REASON_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.REASON, f"reason is longer than {MAX_OPEN_URL_REASON_CHARS} characters"
        )
    return reason


def normalize_result(body: Any) -> tuple[str, str, str | None]:
    """``(outcome, device, device_name)`` from the app's result body, or a refusal."""
    if not isinstance(body, dict):
        raise OpenUrlRefusedError(RefusalCode.OUTCOME, "body must be a JSON object")
    outcome = body.get("outcome")
    if outcome not in OUTCOMES:
        raise OpenUrlRefusedError(RefusalCode.OUTCOME, "outcome must be opened or declined")
    device = body.get("device")
    if device not in DEVICES:
        raise OpenUrlRefusedError(RefusalCode.DEVICE, "device must be iphone, mac or ipad")
    raw_name = body.get("device_name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise OpenUrlRefusedError(RefusalCode.DEVICE, "device_name must be text")
    name = " ".join((raw_name or "").split()) or None
    if name is not None and len(name) > MAX_DEVICE_NAME_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.DEVICE, f"device_name is longer than {MAX_DEVICE_NAME_CHARS} characters"
        )
    return outcome, device, name


def request_tool_input(
    *,
    request_id: str,
    url: str,
    display_host: str,
    reason: str,
    expires_at: str,
    session_name: str,
) -> dict[str, str]:
    """The ``input`` of the card's ``open_url`` tool_use part (exactly these fields)."""
    return {
        "request_id": request_id,
        "url": url,
        "display_host": display_host,
        "reason": reason,
        "expires_at": expires_at,
        "session_name": session_name,
    }


def resolution_payload(
    *,
    status: str,
    resolved_at: str,
    device: str | None = None,
    device_name: str | None = None,
) -> dict[str, str]:
    """The JSON of a resolution ``tool_result``: ``device`` keys only when known."""
    payload = {"status": status}
    if device:
        payload["device"] = device
    if device_name:
        payload["device_name"] = device_name
    payload["resolved_at"] = resolved_at
    return payload


def resolution_part(request_id: str, payload: dict[str, str]) -> dict[str, Any]:
    """The ``tool_result`` part answering the card's tool_use."""
    return {"type": "tool_result", "tool_use_id": request_id, "content": json.dumps(payload)}


def iso_z(moment: Any) -> str:
    """An aware datetime as ISO-8601 UTC with a ``Z`` and whole seconds."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
