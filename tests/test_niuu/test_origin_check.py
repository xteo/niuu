"""Origin check: real sockets against servers these tests start themselves.

Every name and page here is made up. ``OWN`` is the address the test server
listens on; ``localhost`` and ``127.0.0.1`` are names every server has.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import socket
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from cli.registry import PluginRegistry
from niuu.adapters.inbound.rest_instances import _load_remote_sessions
from niuu.adapters.inbound.rest_volundr import _request_embedded
from niuu.adapters.inbound.session_file_stream import EmbeddedPassthroughResponse
from niuu.adapters.outbound.http_instance_probe import HttpInstanceProbeAdapter
from niuu.app import build_root_app
from niuu.config import OriginCheckConfig, OriginCheckSettings
from niuu.origin_check import OriginCheck, RefusalLog, install_origin_check
from niuu.ports.plugin import APIRouteDomain
from niuu.session_proxy import SkuldPortRegistry
from skuld import broker_api
from skuld.config import SkuldSettings
from tests.support.guild_instances import make_instance
from tests.test_cli.conftest import FakePlugin

FOREIGN = "http://foreign.example"
LOGGER = "niuu.origin_check"
SESSION = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(autouse=True)
def _no_ambient_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ORIGIN_CHECK", "ORIGIN_CHECK__MODE", "ORIGIN_CHECK__OWN_NAMES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NIUU_NO_WEB", "true")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _serve(app: FastAPI, port: int) -> AsyncIterator[None]:
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_config=None, timeout_graceful_shutdown=1
        )
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if task.done():
                    raise RuntimeError(f"the server on port {port} did not start")
                await asyncio.sleep(0.01)
        yield
    finally:
        server.should_exit = True
        await task


async def _http(
    port: int, method: str, path: str, headers: list[tuple[str, str]], body: str = ""
) -> tuple[int, dict[str, str], str]:
    """One request written by hand, so Host can be missing, doubled or foreign."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"{method} {path} HTTP/1.1", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in headers]
    if body:
        lines.append(f"Content-Length: {len(body)}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n" + body).encode())
    await writer.drain()
    try:
        async with asyncio.timeout(10):
            answer = (await reader.read()).decode("latin-1")
    finally:
        writer.close()
    head, _, text = answer.partition("\r\n\r\n")
    status, *rest = head.split("\r\n")
    found = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in rest)}
    return int(status.split()[1]), found, text


async def _socket(
    port: int, path: str, *, origin: str | None = None, host: str | None = None
) -> int:
    """101 when the WebSocket opens and echoes, otherwise the refusal's HTTP status."""
    url = f"ws://{host or f'127.0.0.1:{port}'}{path}"
    try:
        async with connect(url, origin=origin, host="127.0.0.1", port=port, proxy=None) as ws:
            await ws.send("hello")
            assert await asyncio.wait_for(ws.recv(), 5) == "echo hello"
            return 101
    except InvalidStatus as refused:
        return refused.response.status_code


def _all(caplog: pytest.LogCaptureFixture) -> list:
    """The lines from the server's start, which is in the fixture, and from the test."""
    return caplog.get_records("setup") + caplog.get_records("call")


async def _echo(websocket: WebSocket) -> None:
    await websocket.accept()
    with contextlib.suppress(Exception):
        while True:
            await websocket.send_text(f"echo {await websocket.receive_text()}")


class _ForgePlugin(FakePlugin):
    """An API mounted under the root app the way Forge's own is."""

    def __init__(self) -> None:
        super().__init__(name="volundr")
        self.effects: list[str] = []
        self.app = FastAPI()

        @self.app.api_route(
            "/api/v1/forge/things", methods=["GET", "POST", "PUT", "PATCH", "DELETE"]
        )
        async def things(request: Request) -> dict[str, bool]:
            self.effects.append(f"{request.method} {(await request.body()).decode()}")
            return {"ok": True}

        @self.app.websocket("/api/v1/forge/live")
        async def live(websocket: WebSocket) -> None:
            await _echo(websocket)

    def create_api_app(self) -> FastAPI:
        return self.app

    def api_route_domains(self) -> tuple[APIRouteDomain, ...]:
        return (APIRouteDomain(name="forge-api", prefixes=("/api/v1/forge",), description="x"),)


class _Forge:
    """The root app with one session, whose broker is a server of its own."""

    def __init__(self) -> None:
        self.port = _free_port()
        self.broker_port = _free_port()
        self.plugin = _ForgePlugin()
        self.broker_saw: list[tuple[str, str | None]] = []
        self.broker = FastAPI()
        # What skuld.broker_api gives its own app.
        self.broker.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        @self.broker.websocket("/session")
        async def session(websocket: WebSocket) -> None:
            await _echo(websocket)

        @self.broker.api_route("/api/message", methods=["GET", "POST"])
        async def message(request: Request) -> dict[str, bool]:
            self.broker_saw.append((request.method, request.headers.get("origin")))
            return {"ok": True}

    @contextlib.asynccontextmanager
    async def running(self, tmp_path: Path) -> AsyncIterator[_Forge]:
        sessions = SkuldPortRegistry(state_file=tmp_path / "state.json", dev_identity=True)
        sessions.register(SESSION, self.broker_port)
        plugins = PluginRegistry()
        plugins.register(self.plugin)
        self.root = build_root_app(
            registry=plugins, host="127.0.0.1", port=self.port, skuld_registry=sessions
        )
        async with _serve(self.broker, self.broker_port), _serve(self.root, self.port):
            yield self

    @property
    def own(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def page(self) -> str:
        return f"http://{self.own}"


@pytest.fixture
def mode() -> str | None:
    return "enforce"


@pytest.fixture
def own_names() -> str | None:
    return None


@pytest.fixture
async def forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str | None, own_names: str | None
) -> AsyncIterator[_Forge]:
    if mode is not None:
        monkeypatch.setenv("ORIGIN_CHECK__MODE", mode)
    if own_names is not None:
        monkeypatch.setenv("ORIGIN_CHECK__OWN_NAMES", own_names)
    async with _Forge().running(tmp_path) as running:
        yield running


SOCKETS = [f"/s/{SESSION}/session", "/api/v1/forge/live"]
THINGS = "/api/v1/forge/things"


@pytest.mark.parametrize("path", SOCKETS)
async def test_a_socket_opens_only_for_our_own_pages(forge: _Forge, path: str) -> None:
    assert await _socket(forge.port, path) == 101
    assert await _socket(forge.port, path, origin=forge.page) == 101
    assert await _socket(forge.port, path, origin=f"http://localhost:{forge.port}") == 101
    for foreign in (
        FOREIGN,
        "null",
        f"https://{forge.own}",
        f"http://127.0.0.1:{forge.port + 1}",
        "http://127.0.0.1",
        f"http://{forge.own}.foreign.example",
        f"http://localhost.foreign.example:{forge.port}",
        f"http://not-localhost:{forge.port}",
        f"http://{forge.own}/",
    ):
        assert await _socket(forge.port, path, origin=foreign) == 403, foreign


@pytest.mark.parametrize("path", SOCKETS)
async def test_a_socket_opens_only_under_our_own_name(forge: _Forge, path: str) -> None:
    assert await _socket(forge.port, path, host=f"localhost:{forge.port}") == 101
    assert await _socket(forge.port, path, host=f"foreign.example:{forge.port}") == 403


async def test_the_host_is_compared_as_a_name(forge: _Forge) -> None:
    async def status(*hosts: str) -> int:
        return (await _http(forge.port, "GET", "/health", [("Host", h) for h in hosts]))[0]

    port = forge.port
    for own in (forge.own, "127.0.0.1", "localhost", f"LocalHost.:{port}", f"[::1]:{port}"):
        assert await status(own) == 200, own
    for own in ("[::1]", "[0:0:0:0:0:0:0:1]"):
        assert await status(own) == 200, own
    for foreign in (
        "foreign.example",
        f"foreign.example:{port}",
        f"localhost.foreign.example:{port}",
        f"xlocalhost:{port}",
        "0.0.0.0",
        "[::2]",
        "[::1",
        "localhost:99999",
        "localhost:80:80",
        "user@localhost",
    ):
        assert await status(foreign) in (400, 403), foreign
    assert await status(forge.own, "foreign.example") in (400, 403)
    assert await status() in (400, 403)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_a_foreign_page_changes_nothing(forge: _Forge, method: str) -> None:
    async def send(origin: str | None, kind: str) -> int:
        headers = [("Host", forge.own), ("Content-Type", kind)]
        headers += [("Origin", origin)] if origin else []
        return (await _http(forge.port, method, THINGS, headers, body="{}"))[0]

    for kind in ("text/plain", "application/json"):
        assert await send(FOREIGN, kind) == 403
        assert await send("null", kind) == 403
    assert forge.plugin.effects == []

    assert await send(forge.page, "application/json") == 200
    assert await send(None, "text/plain") == 200
    assert forge.plugin.effects == [f"{method} {{}}"] * 2


async def test_a_refusal_comes_before_the_body(forge: _Forge) -> None:
    """The announced body is never sent, and the answer still comes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", forge.port)
    writer.write(
        f"POST {THINGS} HTTP/1.1\r\nHost: {forge.own}\r\nOrigin: {FOREIGN}\r\n"
        "Content-Length: 1000\r\n\r\n".encode()
    )
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), 5)
    writer.close()
    assert b" 403 " in line
    assert forge.plugin.effects == []


async def test_a_refusal_says_what_is_wrong(forge: _Forge) -> None:
    status, headers, text = await _http(
        forge.port, "POST", THINGS, [("Host", forge.own), ("Origin", FOREIGN)]
    )
    assert (status, headers["content-type"]) == (403, "application/json")
    answer = json.loads(text)
    assert answer["code"] == "origin_check_page"
    assert "origin_check.own_names" in answer["detail"]

    _, _, text = await _http(forge.port, "GET", "/health", [("Host", "foreign.example")])
    assert json.loads(text)["code"] == "origin_check_name"


async def test_a_session_through_the_proxy(forge: _Forge) -> None:
    path = f"/s/{SESSION}/api/message"
    own = [("Host", forge.own), ("Origin", forge.page)]
    status, headers, _ = await _http(forge.port, "POST", path, own)
    assert status == 200
    assert headers["access-control-allow-origin"] == forge.page
    foreign = [("Host", forge.own), ("Origin", FOREIGN)]
    assert (await _http(forge.port, "POST", path, foreign))[0] == 403
    # The door has judged the page: the broker, which may be older, doesn't do it again.
    assert forge.broker_saw == [("POST", None)]


async def test_only_our_own_pages_may_read(forge: _Forge) -> None:
    async def ask(origin: str, *more: tuple[str, str], method: str = "GET"):
        path = f"/s/{SESSION}/api/message"
        return await _http(
            forge.port, method, path, [("Host", forge.own), ("Origin", origin), *more]
        )

    _, headers, _ = await ask(forge.page)
    assert headers["access-control-allow-origin"] == forge.page
    status, headers, _ = await ask(FOREIGN)
    assert status == 403
    assert not [name for name in headers if name.startswith("access-control-")]
    preflight = ("Access-Control-Request-Method", "POST")
    status, headers, _ = await ask(FOREIGN, preflight, method="OPTIONS")
    assert status == 403
    assert not [name for name in headers if name.startswith("access-control-")]


@pytest.mark.parametrize("own_names", ["forge.example, https://pages.example:3001"])
async def test_the_setting_adds_names_and_pages(forge: _Forge) -> None:
    path = SOCKETS[1]
    port = forge.port
    assert await _socket(port, path, host=f"forge.example:{port}") == 101
    assert await _socket(port, path, origin=f"http://forge.example:{port}") == 101
    assert await _socket(port, path, origin="https://pages.example:3001") == 101
    assert await _socket(port, path, origin="https://pages.example") == 403
    assert await _socket(port, path, origin="http://pages.example:3001") == 403
    # A page elsewhere isn't a name of this server.
    assert await _socket(port, path, host=f"pages.example:{port}") == 403


@pytest.mark.parametrize("own_names", ["forge.example, *", "forge.example, https://a.example/x"])
async def test_a_broken_setting_adds_nothing_and_says_so(
    forge: _Forge, caplog: pytest.LogCaptureFixture
) -> None:
    port = forge.port
    assert await _socket(port, SOCKETS[1], host=f"forge.example:{port}") == 403
    assert await _socket(port, SOCKETS[1], origin=FOREIGN) == 403
    assert await _socket(port, SOCKETS[1], origin=forge.page) == 101
    said = [r for r in _all(caplog) if r.name == LOGGER and "own_names" in r.getMessage()]
    assert len(said) == 1


@pytest.mark.parametrize("mode", [None, "report", "something"])
async def test_report_lets_everything_through_and_writes_it_down(
    forge: _Forge, caplog: pytest.LogCaptureFixture, mode: str | None
) -> None:
    path = f"/s/{SESSION}/session?token=not-a-secret"
    assert await _socket(forge.port, path, origin=FOREIGN) == 101
    assert await _socket(forge.port, path, host=f"foreign.example:{forge.port}") == 101
    status, _, _ = await _http(
        forge.port, "POST", THINGS, [("Host", forge.own), ("Origin", FOREIGN)], body="words"
    )
    assert status == 200
    assert forge.plugin.effects == ["POST words"]

    lines = [r.getMessage() for r in _all(caplog) if r.name == LOGGER]
    written = [line for line in lines if "foreign.example" in line]
    assert len(written) == 3
    assert "/s/*/session" in written[0]
    for text in ("words", "not-a-secret", SESSION):
        assert text not in "\n".join(lines)
    assert len([line for line in lines if "is not a mode" in line]) == (mode == "something")


@pytest.mark.parametrize("mode", ["report", "off"])
async def test_the_proxys_headers_are_unchanged(forge: _Forge) -> None:
    status, headers, _ = await _http(
        forge.port,
        "GET",
        f"/s/{SESSION}/api/message",
        [("Host", forge.own), ("Origin", FOREIGN)],
    )
    assert status == 200
    assert headers["access-control-allow-origin"] == FOREIGN
    assert headers["access-control-allow-credentials"] == "true"
    assert "origin" in headers["vary"].lower()


@pytest.mark.parametrize("mode", ["off"])
async def test_off_is_off(forge: _Forge, caplog: pytest.LogCaptureFixture) -> None:
    assert await _socket(forge.port, SOCKETS[0], origin=FOREIGN) == 101
    assert await _socket(forge.port, SOCKETS[0], host="foreign.example") == 101
    assert not [r for r in caplog.records if r.name == LOGGER and "foreign" in r.getMessage()]


async def test_a_caller_gets_a_few_lines_whatever_it_calls_itself(
    forge: _Forge, caplog: pytest.LogCaptureFixture
) -> None:
    for number in range(20):
        await _http(forge.port, "GET", "/health", [("Host", f"n{number}.foreign.example")])
        await _socket(forge.port, SOCKETS[0], host=f"n{number}.foreign.example")
    lines = [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]
    assert 1 <= len(lines) <= 3


async def test_a_proxys_word_for_the_scheme_adds_no_page(forge: _Forge) -> None:
    said = ("X-Forwarded-Proto", "https")
    for page, expected in ((forge.page, 200), (f"https://{forge.own}", 403)):
        headers = [("Host", forge.own), ("Origin", page), said]
        assert (await _http(forge.port, "GET", "/health", headers))[0] == expected


async def test_an_open_socket_stays_while_others_are_refused(forge: _Forge) -> None:
    async with connect(f"ws://{forge.own}{SOCKETS[0]}", proxy=None) as ws:
        assert await _socket(forge.port, SOCKETS[0], origin=FOREIGN) == 403
        await ws.send("still here")
        assert await asyncio.wait_for(ws.recv(), 5) == "echo still here"


# --- the middleware by itself ----------------------------------------------------


async def _ask(
    check: OriginCheck, *, host: str, origin: str | None = None, **scope: object
) -> list[dict]:
    """The ASGI messages *check* answers one request with."""
    headers = [(b"host", host.encode())] + ([(b"origin", origin.encode())] if origin else [])
    base = {"type": "http", "method": "GET", "path": "/", "headers": headers}
    sent: list[dict] = []

    async def receive() -> dict:
        raise AssertionError("a refusal doesn't read")

    async def send(message: dict) -> None:
        sent.append(message)

    await check({**base, "client": ("192.0.2.9", 1), **scope}, receive, send)
    return sent


async def _passed(scope: dict, receive: object, send) -> None:
    await send({"type": "passed"})


def _check(names: tuple[str, ...] = (), **config: object) -> OriginCheck:
    settings = OriginCheckConfig(**{"mode": "enforce", **config})
    return OriginCheck(_passed, config=settings, names=names)


async def _passes(check: OriginCheck, **request: object) -> bool:
    return (await _ask(check, **request))[0]["type"] == "passed"


async def test_the_address_a_connection_arrives_on_is_ours() -> None:
    check = _check()
    v4: dict = {"server": ("192.0.2.5", 8080)}
    assert await _passes(check, host="192.0.2.5:8080", origin="http://192.0.2.5:8080", **v4)
    assert not await _passes(check, host="192.0.2.6:8080", **v4)
    mapped: dict = {"server": ("::ffff:192.0.2.5", 8080)}
    assert await _passes(check, host="192.0.2.5:8080", **mapped)
    v6: dict = {"server": ("2001:db8::5", 80)}
    assert await _passes(check, host="[2001:DB8:0::5]", origin="http://[2001:db8::5]", **v6)
    assert not await _passes(check, host="[2001:db8::6]", **v6)


async def test_what_the_configuration_calls_the_server_is_ours() -> None:
    check = _check(names=("0.0.0.0", "Box.net.example", "https://public.example:8443", "::1"))
    at: dict = {"server": ("127.0.0.1", 8080)}
    for own in ("box.net.example", "box", "public.example", socket.gethostname()):
        assert await _passes(check, host=f"{own}:8080", **at), own
    assert await _passes(check, host="box", origin="https://public.example:8443", **at)
    for foreign in ("0.0.0.0", "net.example", "box.other.example"):
        assert not await _passes(check, host=foreign, **at), foreign
    assert await _passes(_check(own_names=["0.0.0.0"]), host="0.0.0.0:8080", **at)


async def test_the_names_the_configuration_has_elsewhere_are_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "config.yaml"
    file.write_text("host_identity: {tailnet_name: box.net.example}\n")
    monkeypatch.setenv("NIUU_CONFIG", str(file))
    monkeypatch.setenv("NIUU_SERVER_HOST", "192.0.2.7")
    monkeypatch.setenv("NIUU_SERVER_PUBLIC_HOST", "public.example")
    monkeypatch.setenv("ORIGIN_CHECK__MODE", "enforce")
    root = build_root_app(registry=PluginRegistry(), host="0.0.0.0", port=1)
    installed = root.user_middleware[0]
    assert installed.cls is OriginCheck
    check = OriginCheck(_passed, **installed.kwargs)
    for own in ("box.net.example", "box", "192.0.2.7", "public.example"):
        assert await _passes(check, host=own, server=("127.0.0.1", 1)), own
    monkeypatch.setenv("HOST_IDENTITY__TAILNET_NAME", "other.net.example")
    assert "other.net.example" in OriginCheckSettings().names


def test_a_broken_value_elsewhere_doesnt_stop_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = tmp_path / "config.yaml"
    file.write_text("git: {github: 7}\ncors: 7\nserver_host: 7\nhost_identity: {tailnet_name: }\n")
    monkeypatch.setenv("NIUU_CONFIG", str(file))
    settings = OriginCheckSettings()
    assert (settings.names, settings.origin_check.mode) == ([], "report")
    file.write_text("host_identity: 7\n")
    assert OriginCheckSettings().names == []


@pytest.mark.parametrize(
    ("module", "factory"),
    [
        ("volundr.main", "create_app"),
        ("volundr.catalog.app", "create_catalog_app"),
        ("guild.app", "create_app"),
        ("cli.shared_host", "create_app"),
    ],
)
def test_every_app_that_runs_alone_has_it_first(module: str, factory: str) -> None:
    app = getattr(importlib.import_module(module), factory)()
    assert app.user_middleware[0].cls is OriginCheck


@pytest.fixture
def embedded() -> FastAPI:
    """A Forge in this process, reached under a made-up name, with the check on."""
    app = FastAPI()

    @app.get("/api/v1/forge/sessions")
    async def sessions() -> list[dict[str, str]]:
        return [{"id": "one"}]

    install_origin_check(app, OriginCheckConfig(mode="enforce"))
    return app


async def test_calls_from_inside_have_passed_the_door(embedded: FastAPI) -> None:
    path = "/api/v1/forge/sessions"
    transport = httpx.ASGITransport(app=embedded)
    async with httpx.AsyncClient(transport=transport, base_url="http://embedded.local") as client:
        assert (await client.get(path)).status_code == 403

    instance = make_instance("one", base_url="", config={"transport": "embedded"})
    instance.config["health_path"] = path
    probe = HttpInstanceProbeAdapter(timeout_seconds=5.0, embedded_app=embedded)
    assert (await probe.probe(instance)).ok
    assert (await _request_embedded(embedded, method="GET", path="/sessions")).status_code == 200
    request = Request({"type": "http", "headers": []})
    assert await _load_remote_sessions(instance, request, embedded_app=embedded) == [{"id": "one"}]

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    async def receive() -> dict:
        return {"type": "http.request", "body": b""}

    page = {"origin": "https://pages.example"}
    relayed = EmbeddedPassthroughResponse(embedded, method="GET", path=path, headers=page)
    await relayed({"type": "http"}, receive, send)
    assert sent[0]["status"] == 200


async def test_a_refused_socket_is_closed_before_it_opens() -> None:
    sent = await _ask(_check(), host="foreign.example", type="websocket")
    assert [(m["type"], m["code"]) for m in sent] == [("websocket.close", 1008)]


async def test_the_lines_left_out_are_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("niuu.origin_check._LOG_WINDOW_SECONDS", 0.05)
    log = RefusalLog()
    for number in range(10):
        scope = {"path": "/api/v1/things/42", "client": ("192.0.2.9", number)}
        log.write(scope, "refused", "name", f"n{number}.example")
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 3
    assert "/api/v1/things/...: foreign name n0.example, from 192.0.2.9" in lines[0]
    await asyncio.sleep(0.2)
    assert "7 more in the last minute, among them n3.example" in caplog.records[-1].getMessage()
    log.write(scope, "refused", "name", "again.example")
    assert "again.example" in caplog.records[-1].getMessage()


# --- the setting -----------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["", "SKULD__"])
@pytest.mark.parametrize(
    ("block", "mode", "own_names", "problems"),
    [
        ("{mode: off}", "off", [], 0),
        ("{mode: ENFORCE, own_names: [Forge.example.]}", "enforce", ["forge.example"], 0),
        ("{own_names: 'a.example, https://b.example:443'}", "report", ["a.example"], 0),
        ("{mode: 7, own_names: 7}", "report", [], 2),
        ("{own_names: [a.example, 7]}", "report", [], 1),
        ("{own_names: ['a.example:8080']}", "report", [], 1),
        ("{own_names: ['']}", "report", [], 1),
        ("{own_names: ['a.example', 'https://b.example/']}", "report", ["a.example"], 0),
        ("[enforce]", "report", [], 1),
        ("enforce", "report", [], 1),
        ("", "report", [], 0),
        ("{modus: enforce}", "report", [], 1),
    ],
)
def test_the_setting_from_a_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    block: str,
    mode: str,
    own_names: list[str],
    problems: int,
) -> None:
    file = tmp_path / "config.yaml"
    file.write_text(f"origin_check: {block}\n")
    config = _settings_from(file, monkeypatch, skuld=bool(prefix))
    assert config.mode == mode
    assert [name for name in config.own_names if "://" not in name] == own_names
    assert len(config.problems) == problems


@pytest.mark.parametrize("skuld", [False, True])
@pytest.mark.parametrize(
    ("env", "mode", "own_names", "problems"),
    [
        ({"__MODE": "enforce"}, "enforce", ["file.example"], 0),
        ({"__MODE": ""}, "report", ["file.example"], 1),
        ({"__OWN_NAMES": "a.example,b.example"}, "off", ["a.example", "b.example"], 0),
        ({"__OWN_NAMES": '["a.example"]'}, "off", ["a.example"], 0),
        ({"__OWN_NAMES": '["a.example"'}, "off", [], 1),
        ({"__OWN_NAMES": "[::2]"}, "off", ["[::2]"], 0),
        ({"__OWN_NAMES": ""}, "off", [], 0),
        ({"": "enforce"}, "report", [], 1),
    ],
)
def test_the_setting_from_the_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skuld: bool,
    env: dict[str, str],
    mode: str,
    own_names: list[str],
    problems: int,
) -> None:
    """The environment wins over the file, one key at a time."""
    file = tmp_path / "config.yaml"
    file.write_text("origin_check: {mode: off, own_names: [file.example]}\n")
    for key, value in env.items():
        monkeypatch.setenv(f"{'SKULD__' if skuld else ''}ORIGIN_CHECK{key}", value)
    config = _settings_from(file, monkeypatch, skuld=skuld)
    assert (config.mode, config.own_names) == (mode, own_names)
    assert len(config.problems) == problems


def _settings_from(
    file: Path, monkeypatch: pytest.MonkeyPatch, *, skuld: bool
) -> OriginCheckConfig:
    if skuld:
        monkeypatch.setitem(SkuldSettings.model_config, "yaml_file", [file])
        return SkuldSettings().origin_check
    monkeypatch.setenv("NIUU_CONFIG", str(file))
    return OriginCheckSettings().origin_check


# --- the session broker ---------------------------------------------------------


@contextlib.asynccontextmanager
async def _broker(monkeypatch: pytest.MonkeyPatch, **ws_auth: object) -> AsyncIterator[int]:
    """The broker's real routes on a fresh app, bound as the broker binds itself."""
    app = FastAPI()
    app.router.routes.extend(broker_api.app.router.routes)

    async def handle(websocket: WebSocket, *_: object) -> None:
        await _echo(websocket)

    broker = SimpleNamespace(
        _settings=SkuldSettings(ws_auth=ws_auth),
        _ws_identity=None,
        handle_websocket=handle,
        handle_cli_websocket=handle,
        handle_ravn_websocket=handle,
    )
    monkeypatch.setattr(broker_api, "app", app)
    monkeypatch.setattr(broker_api, "_broker_getter", broker_api._broker_getter)
    monkeypatch.setattr(broker_api, "_log_buffer", broker_api._log_buffer)
    broker_api.bind_broker(lambda: broker, deque())
    port = _free_port()
    async with _serve(app, port):
        yield port


@pytest.mark.parametrize("path", ["/session", "/ws/cli/one", "/ws/ravn/one"])
async def test_a_broker_socket_opens_only_for_our_own(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setenv("SKULD__ORIGIN_CHECK__MODE", "enforce")
    async with _broker(monkeypatch) as port:
        assert await _socket(port, path) == 101
        assert await _socket(port, path, host=f"localhost:{port}") == 101
        assert await _socket(port, path, origin=f"http://127.0.0.1:{port}") == 101
        assert await _socket(port, path, origin=FOREIGN) == 403
        assert await _socket(port, path, host=f"foreign.example:{port}") == 403


async def test_a_broker_reports_by_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with _broker(monkeypatch) as port:
        assert await _socket(port, "/session", origin=FOREIGN) == 101
    assert [r for r in caplog.records if r.name == LOGGER and FOREIGN in r.getMessage()]


async def test_the_broker_asks_who_calls_before_it_reads_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SKULD__ORIGIN_CHECK__MODE", "enforce")
    async with _broker(monkeypatch, enforce_ownership=True):
        outermost = broker_api.app.user_middleware[0].cls.__name__
    assert outermost == "OriginCheck"


async def test_a_foreign_page_changes_nothing_at_the_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SKULD__ORIGIN_CHECK__MODE", "enforce")
    async with _broker(monkeypatch) as port, httpx.AsyncClient() as client:
        url = f"http://127.0.0.1:{port}/api/present-file"
        assert (await client.post(url, headers={"Origin": FOREIGN})).status_code == 403
        answer = await client.post(url, headers={"Origin": FOREIGN})
        assert answer.json()["code"] == "origin_check_page"
