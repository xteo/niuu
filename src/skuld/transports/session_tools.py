"""Broker-provided session capabilities every transport wires into its agent.

The broker builds one :class:`SessionTools` per start and hands it to whichever
transport it constructs. A transport uses it to:

* export :attr:`SessionTools.env` into the agent process (the present-file shim's
  URL and the loopback token *file*),
* prepend :attr:`SessionTools.instructions` to the prompt it gives the agent,
* write generated engine configs (Claude MCP config, hook settings) into the
  broker-owned :attr:`SessionTools.runtime_dir` instead of the workspace, and
* authenticate Claude HTTP hooks with :attr:`SessionTools.loopback_authorization`.

Transports constructed without one (unit tests, harnesses) keep their previous
behaviour.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from niuu.question_standard import QUESTION_STANDARD
from skuld.session_runtime import write_private_file
from skuld.transports.mcp_config import build_claude_mcp_payload

PRESENT_FILE_URL_ENV = "FORGE_PRESENT_FILE_URL"
OPEN_URL_URL_ENV = "FORGE_OPEN_URL_URL"
FORGE_DESCRIBE_URL_ENV = "FORGE_DESCRIBE_URL"
FORGE_ICON_URL_ENV = "FORGE_ICON_URL"
FORGE_NOTIFY_URL_ENV = "FORGE_NOTIFY_URL"
#: The per-call HTTP timeout of forge-notify / present-file --notify:
#: ``forge_mcp.broker_request_timeout_s``, which exceeds notify's slowest legal send.
FORGE_NOTIFY_TIMEOUT_ENV = "FORGE_NOTIFY_TIMEOUT_S"
BROKER_TOKEN_FILE_ENV = "FORGE_BROKER_TOKEN_FILE"
CLAUDE_MCP_CONFIG_FILE = "claude-mcp.json"

PRESENT_FILE_INSTRUCTION = """\
FILE DELIVERY: when you produce a file the user should SEE or open (a report, image, PDF, diagram, \
screenshot, chart, or build artifact), run `present-file <path> [--caption "…"] [--title "…"]`. It \
surfaces the file in the user's app as a tappable card that opens in the file preview. The path \
must be under the session workspace or your home directory: write scratch files to ~/tmp/, not \
/tmp, which is refused. Use it for finished deliverables the user would want to open — not for \
routine tool output or intermediate files."""

OPEN_URL_INSTRUCTION = """\
OPEN A LINK: when the user must see or act on a web page themselves (a login or OAuth consent, a \
dashboard, a review page), run `open-url <https-url> --reason "…"`. It asks their iPhone or Mac to \
open it: a card they open with one tap. Add `--wait` when your next step depends on it (a login): \
it blocks until they open (exit 0) or decline (3) it, or it expires (4); the default wait is 90 s. \
It prints the request id on stderr at once: for longer waits, poll `open-url --status <id>` rather \
than outlast your tool's timeout. Never for pages you can fetch yourself, and never put secrets in \
the URL or the reason."""

FORGE_NOTIFY_INSTRUCTION = """\
NOTIFICATIONS: the `{server}` MCP server's `notify` tool sends the user a notification about this \
session (inline in the chat, in the Forge Activities feed and, through their rules, on their \
phone). Notify only when the user would want to be interrupted: when the task they asked for is \
done (kind=milestone, title = the outcome; Forge sends nothing when a turn ends, so this is their \
"done" signal), when you need them (kind=decision to choose, kind=attention to act or unblock: \
both are questions, sent with question=true and an ask, see below), and when a failure stops the \
work (kind=error). Never notify for turn \
ends, chat replies, plans or progress; if in doubt, don't. Title: the outcome or the ask in one \
plain line; body: at most one short sentence of new context. Link artifacts (PRs, presented \
files). When the outcome IS a file, make it the notification in one line: \
`present-file <path> --notify "title" [--summary "…"]` (presents it and notifies with it \
attached); `forge-notify --kind … --title … [--attach <path> …]` sends one from a script. \
The same server's `environment` tool describes where this session runs.

QUESTIONS: """ + QUESTION_STANDARD.replace("{", "{{").replace("}", "}}")


SESSION_DESCRIPTION_INSTRUCTION = """\
SESSION DESCRIPTION: keep a one-line description of what this session is doing current, so anyone \
glancing at the session list (web, phone) can tell. Run `forge-describe --short "…"` when you \
start, whenever the phase of the work changes, when blocked ("Blocked on …") and when done \
("Done: …"); add `--long "…"` or `--long-file <path>` for the fuller status (markdown) someone \
opening the session would want. The `{server}` MCP server's `describe_session` tool does the \
same."""


SESSION_ICON_INSTRUCTION = """\
SESSION ICON: if this session has a clear identity (a project, a person, a product), register its \
icon once when it starts with `forge-icon <path>` (a square PNG, JPEG or HEIC, 64-2048 px, at most \
2 MiB; `forge-icon --clear` removes it). The `{server}` MCP server's `set_session_icon` tool does \
the same. Never generate a new icon every turn."""


def capability_instructions(*, forge_mcp_server: str | None) -> str:
    """Capability text: present-file and open-url always; notify, descriptions and icon when
    the MCP is on."""
    parts = [PRESENT_FILE_INSTRUCTION, OPEN_URL_INSTRUCTION]
    if forge_mcp_server:
        parts.append(FORGE_NOTIFY_INSTRUCTION.format(server=forge_mcp_server))
        parts.append(SESSION_DESCRIPTION_INSTRUCTION.format(server=forge_mcp_server))
        parts.append(SESSION_ICON_INSTRUCTION.format(server=forge_mcp_server))
    return "\n\n".join(parts)


@dataclass(frozen=True)
class SessionTools:
    """What the broker offers the agent for this start."""

    runtime_dir: Path
    env: Mapping[str, str] = field(default_factory=dict)
    instructions: str = ""
    loopback_authorization: str = ""
    claude_plugin_dirs: tuple[Path, ...] = ()
    codex_skill_roots: tuple[Path, ...] = ()

    def write_claude_mcp_config(self, payload: dict[str, Any] | None) -> Path | None:
        """Write Claude's ``--mcp-config`` document (0600) and return its path."""
        if payload is None:
            return None
        path = self.runtime_dir / CLAUDE_MCP_CONFIG_FILE
        write_private_file(path, json.dumps(payload, indent=2))
        return path


def compose_prompt(*parts: str) -> str:
    """Join non-empty prompt sections with a blank line."""
    return "\n\n".join(part for part in parts if part)


def claude_cli_args(
    tools: SessionTools | None,
    *,
    mcp_servers: list[dict[str, Any]],
    legacy_mcp_config: str | None,
    system_prompt: str,
    include_system_prompt: bool,
) -> list[str]:
    """Claude CLI flags for capability text, MCP servers and session plugins.

    With broker SessionTools the MCP config is a 0600 file in the runtime dir and the
    capability instructions are appended even on ``--resume`` (appended prompts do not
    persist across invocations); without them the legacy inline JSON is kept.
    """
    args: list[str] = []
    appended = compose_prompt(
        tools.instructions if tools else "",
        system_prompt if include_system_prompt else "",
    )
    if appended:
        args.extend(["--append-system-prompt", appended])
    mcp_config = legacy_mcp_config
    if tools is not None:
        path = tools.write_claude_mcp_config(build_claude_mcp_payload(mcp_servers))
        mcp_config = str(path) if path else None
    if mcp_config:
        args.extend(["--mcp-config", mcp_config])
    for plugin_dir in tools.claude_plugin_dirs if tools else ():
        args.extend(["--plugin-dir", str(plugin_dir)])
    return args
