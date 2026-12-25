"""Origin check: which names and pages may reach Forge and its session brokers.

One ASGI middleware, added last so that it stands before every route and every other
middleware of the app: a route added later has it without anybody thinking of it. It
only ever refuses; who may do what is still decided behind it.

- **Host**, on every request and WebSocket: one of this server's own names.
- **Origin**, when one is sent: one of its own pages. Programs send none.

``origin_check.mode`` decides what happens (``niuu.config.OriginCheckConfig``). Only
the moment a connection opens is looked at, so an open one is never cut.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from collections.abc import Iterable
from ipaddress import ip_address

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from niuu.config import OriginCheckConfig, OriginCheckSettings
from niuu.domain.origin_names import address_name, page_at, read_page, split_host

logger = logging.getLogger(__name__)

#: Set on the ASGI scope, which no caller can reach, once a request has been judged.
_JUDGED = "niuu.origin_check"
#: Every machine's names for itself; the last is what a container calls its host.
_LOCAL_NAMES = ("localhost", "127.0.0.1", "[::1]", "host.docker.internal")
_ANY_ADDRESS = ("0.0.0.0", "[::]")

_LOG_WINDOW_SECONDS = 60.0
_LINES_PER_CALLER = 3
#: Bounds the table of callers; what isn't written one by one is counted.
_CALLERS_PER_WINDOW = 50
_NAMES_IN_SUMMARY = 5
_SHOWN_LENGTH = 100
_SHOWN_SEGMENTS = 3
_WORD = re.compile(r"[a-z][a-z_-]{0,23}|v[0-9]{1,2}")

_ANSWERS = {
    "name": (
        "origin_check_name",
        "This server doesn't answer to that name. If the name is its own, add it to "
        "origin_check.own_names in this server's configuration.",
    ),
    "page": (
        "origin_check_page",
        "This page may not use this server. If the page is ours, add its address "
        "(https://name:port) to origin_check.own_names in this server's configuration.",
    ),
}


def install_origin_check(
    app: Starlette, config: OriginCheckConfig | None = None, *, names: Iterable[str | None] = ()
) -> None:
    """Put the check before everything else in *app*; call it after the last middleware.

    Without a *config* the platform's own is read, with the names it has for this
    server. *names* are those only the caller knows. An app gets the check once: a
    broker may be bound again.
    """
    if any(middleware.cls is OriginCheck for middleware in app.user_middleware):
        return
    if config is None:
        settings = OriginCheckSettings()
        config = settings.origin_check
        names = (*names, *settings.names)
    app.add_middleware(OriginCheck, config=config, names=tuple(name for name in names if name))


def inside(app: ASGIApp) -> ASGIApp:
    """*app* for a call from this same process, which has passed the door already."""

    async def call(scope: Scope, receive: Receive, send: Send) -> None:
        await app({**scope, _JUDGED: True}, receive, send)

    return call


class OriginCheck:
    """The middleware. See the module's text."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        config: OriginCheckConfig,
        names: tuple[str, ...] = (),
    ) -> None:
        self._app = app
        self._mode = config.mode
        self._problems = config.problems
        self._names, self._pages = _known(config.own_names, names)
        self._log = RefusalLog()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            self._say_what_applies()
        if scope["type"] not in ("http", "websocket") or scope.get(_JUDGED):
            await self._app(scope, receive, send)
            return
        scope[_JUDGED] = True
        foreign = None if self._mode == "off" else self._judge(scope)
        if foreign is None:
            await self._app(scope, receive, send)
            return
        kind, shown = foreign
        refuses = self._mode == "enforce"
        self._log.write(scope, "refused" if refuses else "would refuse", kind, shown)
        if refuses:
            await _refuse(kind, scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _say_what_applies(self) -> None:
        """Once, by the app the server runs: the ones mounted in it get no lifespan call."""
        for problem in self._problems:
            logger.warning("%s", problem)
        logger.info(
            "origin check: %s; own names %s; added pages %s",
            self._mode,
            ", ".join(sorted(self._names)),
            ", ".join(sorted(self._pages)) or "none",
        )

    def _judge(self, scope: Scope) -> tuple[str, str] | None:
        """What is foreign about a request, ``name`` or ``page``, and how to show it."""
        hosts = _header(scope, b"host")
        origins = _header(scope, b"origin")
        address, port = scope.get("server") or (None, None)
        names = self._names
        # A socket file has a path and no port.
        if address and port is not None:
            names = names | {address_name(address)}

        host = split_host(hosts[0]) if len(hosts) == 1 else None
        if host is None:
            return "name", "unreadable" if len(hosts) == 1 else f"{len(hosts)} Host headers"
        if host[0] not in names:
            return "name", host[0]
        if not origins:
            return None
        # Forge itself speaks http; where TLS ends in front of it, the setting has the page.
        pages = self._pages | {page_at("http", name, port) for name in names}
        if len(origins) == 1 and origins[0] in pages:
            return None
        return "page", _shown_page(origins)


class RefusalLog:
    """A few lines a minute for one caller, whatever it calls itself; the rest is counted."""

    def __init__(self) -> None:
        self._lines: dict[str, int] = {}
        self._left_out = 0
        self._left_out_names: set[str] = set()

    def write(self, scope: Scope, verdict: str, kind: str, shown: str) -> None:
        caller = _shown_caller(scope)
        shown = shown[:_SHOWN_LENGTH]
        if not self._lines:
            asyncio.get_running_loop().call_later(_LOG_WINDOW_SECONDS, self._close_window)
        lines = self._lines.get(caller, 0)
        is_full = not lines and len(self._lines) >= _CALLERS_PER_WINDOW
        if is_full or lines >= _LINES_PER_CALLER:
            self._left_out += 1
            if len(self._left_out_names) < _NAMES_IN_SUMMARY:
                self._left_out_names.add(shown)
            return
        self._lines[caller] = lines + 1
        logger.warning(
            "origin check: %s %s %s: foreign %s %s, from %s",
            verdict,
            scope.get("method", "WebSocket"),
            _shown_path(scope["path"]),
            kind,
            shown,
            caller,
        )

    def _close_window(self) -> None:
        if self._left_out:
            logger.warning(
                "origin check: %d more in the last minute, among them %s",
                self._left_out,
                ", ".join(sorted(self._left_out_names)),
            )
        self._lines.clear()
        self._left_out = 0
        self._left_out_names.clear()


def _known(
    added: Iterable[str], configured: Iterable[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """The names and the pages that are ours from the start."""
    names = set(_LOCAL_NAMES)
    pages: set[str] = set()
    for entry in (socket.gethostname(), *configured):
        page = read_page(entry.rstrip("/"))
        host = split_host(page.partition("://")[2] if page else address_name(entry))
        if page:
            pages.add(page)
        if host:
            names |= {host[0], _short(host[0])}
    # Listening on every address is no name; only the setting can say it is one.
    names.difference_update(_ANY_ADDRESS)
    for entry in added:
        if "://" in entry:
            pages.add(entry)
            continue
        names.add(entry)
    return frozenset(names), frozenset(pages)


def _short(name: str) -> str:
    """The first word of a name, which the tailnet and the local network answer to."""
    if name.startswith("[") or name.replace(".", "").isdigit():
        return name
    return name.partition(".")[0]


def _header(scope: Scope, name: bytes) -> list[str]:
    return [value.decode("latin-1") for key, value in scope["headers"] if key.lower() == name]


def _shown_caller(scope: Scope) -> str:
    """The caller's address; nothing that isn't one is written down."""
    address = str((scope.get("client") or ("",))[0])
    try:
        return str(ip_address(address))
    except ValueError:
        return "an unknown address"


def _shown_page(origins: list[str]) -> str:
    if len(origins) > 1:
        return f"{len(origins)} Origin headers"
    if origins[0] == "null":
        return "null"
    return read_page(origins[0]) or "unreadable"


def _shown_path(path: str) -> str:
    """The path's first words, enough to tell the service; what follows can name things."""
    segments = path.split("/")[1:]
    shown = [part if _WORD.fullmatch(part) else "*" for part in segments[:_SHOWN_SEGMENTS]]
    if len(segments) > _SHOWN_SEGMENTS:
        shown.append("...")
    return "/" + "/".join(shown)


async def _refuse(kind: str, scope: Scope, receive: Receive, send: Send) -> None:
    """403 with a reason, before the body is read or the WebSocket opens."""
    code, detail = _ANSWERS[kind]
    if scope["type"] == "websocket":
        # Before the handshake this is a 403. uvicorn can send the text along, but then
        # writes an error of its own each time, past the limit on lines.
        await send({"type": "websocket.close", "code": 1008, "reason": code})
        return
    answer = JSONResponse(
        {"code": code, "detail": detail}, status_code=403, headers={"Cache-Control": "no-store"}
    )
    await answer(scope, receive, send)
