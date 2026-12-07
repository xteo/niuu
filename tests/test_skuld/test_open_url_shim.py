"""The ``open-url`` PATH shim (LEX-3033): its requests, its output and its exit codes.

The installed script runs as a real process against a fake broker loopback that answers
like ``/api/open-url``; it must send the token from the file, never print it, and map
the outcome to the contract's exit codes (0 opened, 3 declined, 4 expired or the wait
ran out, 2 refused, 1 other).
"""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from skuld.transports.session_tools import BROKER_TOKEN_FILE_ENV, OPEN_URL_URL_ENV
from skuld.transports.tool_shims import ensure_codex_tool_shims

RID = "ou_" + "a" * 32
TOKEN = "loopback-secret-value"


class FakeLoopback:
    """Answers POST /api/open-url and GET /api/open-url/{id}[?wait=N] with set replies."""

    def __init__(self) -> None:
        self.create: tuple[int, dict[str, Any]] = (
            200,
            {
                "request_id": RID,
                "status": "pending",
                "display_host": "example.com",
                "expires_at": "2026-12-07T12:10:00Z",
                "notified": True,
                "default_wait_seconds": 300,
            },
        )
        self.state: tuple[int, dict[str, Any]] = (200, {"request_id": RID, "status": "pending"})
        self.requests: list[dict[str, Any]] = []
        loopback = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _send(self, reply: tuple[int, dict[str, Any]]) -> None:
                data = json.dumps(reply[1]).encode()
                self.send_response(reply[0])
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self, body: Any) -> None:
                loopback.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "authorization": self.headers.get("authorization"),
                        "body": body,
                    }
                )

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("content-length") or 0)
                self._record(json.loads(self.rfile.read(length) or b"{}"))
                self._send(loopback.create)

            def do_GET(self) -> None:  # noqa: N802
                self._record(None)
                self._send(loopback.state)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/open-url"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def loopback() -> Iterator[FakeLoopback]:
    fake = FakeLoopback()
    try:
        yield fake
    finally:
        fake.server.shutdown()


@pytest.fixture
def shim(tmp_path, loopback):
    token_file = tmp_path / "token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    bin_dir, env = ensure_codex_tool_shims(
        str(tmp_path / "ws"),
        session_env={OPEN_URL_URL_ENV: loopback.url, BROKER_TOKEN_FILE_ENV: str(token_file)},
    )

    def run(*args: str, environ: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(bin_dir / "open-url"), *args],
            env={"PATH": "/usr/bin:/bin", **(env if environ is None else environ)},
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


def test_the_shim_is_installed_executable(tmp_path):
    bin_dir, _ = ensure_codex_tool_shims(str(tmp_path / "ws"))
    assert bin_dir is not None
    script = bin_dir / "open-url"
    assert script.is_file() and script.stat().st_mode & 0o111
    assert script.read_text().startswith("#!/usr/bin/env python3")


def test_without_wait_it_prints_the_request_and_exits_zero(shim, loopback):
    done = shim("https://example.com/x", "--reason", "Look at this", "--ttl", "120")
    assert done.returncode == 0, done.stderr
    printed = json.loads(done.stdout)
    assert printed == {
        "request_id": RID,
        "status": "pending",
        "expires_at": "2026-12-07T12:10:00Z",
    }
    (sent,) = loopback.requests
    assert sent["method"] == "POST" and sent["path"] == "/api/open-url"
    assert sent["body"] == {"url": "https://example.com/x", "reason": "Look at this", "ttl": 120}
    assert sent["authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in done.stdout + done.stderr


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ({"status": "opened", "device": "iphone", "resolved_at": "2026-12-07T12:01:00Z"}, 0),
        ({"status": "declined", "device": "mac"}, 3),
        ({"status": "expired"}, 4),
        ({"status": "pending"}, 4),  # the wait ran out before an answer
    ],
)
def test_wait_maps_the_outcome_to_the_exit_code(shim, loopback, state, code):
    loopback.state = (200, {"request_id": RID, **state})
    done = shim("https://example.com/x", "--wait", "45")
    assert done.returncode == code, done.stderr
    assert json.loads(done.stdout)["status"] == state["status"]
    get = loopback.requests[-1]
    assert get["method"] == "GET"
    assert urlsplit(get["path"]).path == f"/api/open-url/{RID}"
    assert parse_qs(urlsplit(get["path"]).query) == {"wait": ["45"]}


def test_wait_without_seconds_uses_the_brokers_default(shim, loopback):
    loopback.state = (200, {"request_id": RID, "status": "opened", "device": "mac"})
    done = shim("--wait", "https://example.com/x")
    assert done.returncode == 0, done.stderr
    assert parse_qs(urlsplit(loopback.requests[-1]["path"]).query) == {"wait": ["300"]}
    assert "on mac" in done.stderr


def test_a_refused_url_exits_two_with_its_code(shim, loopback):
    loopback.create = (400, {"detail": "only http and https URLs can be opened", "code": "scheme"})
    done = shim("ftp://example.com/")
    assert done.returncode == 2
    assert "refused (scheme)" in done.stderr
    assert done.stdout == ""


def test_usage_errors_exit_two(shim):
    assert shim().returncode == 2
    assert shim("--ttl", "abc", "https://example.com/").returncode == 2
    assert shim("https://a.example/", "https://b.example/").returncode == 2
    assert shim("--bogus", "https://example.com/").returncode == 2
    assert shim("--status", RID, "https://example.com/").returncode == 2


def test_status_reads_a_request(shim, loopback):
    loopback.state = (200, {"request_id": RID, "status": "declined", "device": "ipad"})
    done = shim("--status", RID)
    assert done.returncode == 3
    assert json.loads(done.stdout)["device"] == "ipad"
    assert loopback.requests[-1]["path"] == f"/api/open-url/{RID}"
    loopback.state = (404, {"detail": "unknown open-url request"})
    assert shim("--status", RID).returncode == 1


def test_other_failures_exit_one(shim, loopback, tmp_path):
    loopback.create = (500, {"detail": "boom"})
    assert shim("https://example.com/").returncode == 1
    unavailable = shim("https://example.com/", environ={})
    assert unavailable.returncode == 1 and "not available" in unavailable.stderr
    missing_token = shim(
        "https://example.com/",
        environ={OPEN_URL_URL_ENV: loopback.url, BROKER_TOKEN_FILE_ENV: str(tmp_path / "none")},
    )
    assert missing_token.returncode == 1 and "broker token" in missing_token.stderr


def test_the_session_env_and_prompt_offer_open_url():
    from skuld.transports.session_tools import OPEN_URL_INSTRUCTION, capability_instructions

    text = capability_instructions(forge_mcp_server=None)
    assert OPEN_URL_INSTRUCTION in text
    assert "open-url <https-url> --reason" in text
    assert "never put secrets" in text
    assert (
        Path(__file__).resolve().parents[2].joinpath(".claude/skills/open-url/SKILL.md").is_file()
    )
