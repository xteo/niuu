"""LEX-3029: the voiceRunner as a full-tools runner (``claude_stream.full_tools``).

Full tools is the read-only runner without ``--tools ''``: strict MCP config,
dontAsk, every MCP server required at init, tool search off and no stdio
permission peer all stay, and ``--allowedTools`` names the built-ins first and
the MCP allowlist after them. With it off, nothing changes.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skuld.broker import Broker
from skuld.config import SkuldSettings
from skuld.transports.persistent_subprocess import PersistentSubprocessTransport
from tests.test_skuld.test_voice_runner_delivery import Harness, fake_claude  # noqa: F401

PERSISTENT = "skuld.transports.persistent_subprocess.PersistentSubprocessTransport"
BUILTINS = ["Bash", "Read", "Edit", "Write", "Glob", "Grep", "WebFetch", "WebSearch", "Task"]
MCP_ALLOWLIST = ["mcp__lexi_runner__*", "mcp__forge__send_message"]
RUNNER_BASE = [
    "claude",
    "-p",
    "--output-format",
    "stream-json",
    "--input-format",
    "stream-json",
    "--verbose",
    "--model",
    "claude-opus-5-5",
    "--effort",
    "medium",
    "--fallback-model",
    "claude-sonnet-5-5",
    "--setting-sources",
    "project,local",
    "--replay-user-messages",
]


def _runner(tmp_path: Path, **kwargs) -> PersistentSubprocessTransport:
    return PersistentSubprocessTransport(
        str(tmp_path),
        model="claude-opus-5-5",
        reasoning_effort="medium",
        setting_sources="project,local",
        fallback_model="claude-sonnet-5-5",
        replay_user_messages=True,
        allowed_mcp_tools=MCP_ALLOWLIST,
        queued_delivery=True,
        **kwargs,
    )


class TestCommand:
    def test_full_tools_command(self, tmp_path: Path) -> None:
        command = _runner(
            tmp_path, full_tools=True, allowed_builtin_tools=BUILTINS
        )._build_command()
        assert command == [
            *RUNNER_BASE,
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join([*BUILTINS, *MCP_ALLOWLIST]),
        ]
        assert "--tools" not in command

    def test_off_is_the_read_only_command(self, tmp_path: Path) -> None:
        """Flag off: the exact LEX-3002 command, with or without builtins configured."""
        expected = [
            *RUNNER_BASE,
            "--tools",
            "",
            "--strict-mcp-config",
            "--permission-mode",
            "dontAsk",
            "--allowedTools",
            ",".join(MCP_ALLOWLIST),
        ]
        assert _runner(tmp_path, read_only_mcp_only=True)._build_command() == expected
        assert (
            _runner(
                tmp_path, read_only_mcp_only=True, allowed_builtin_tools=BUILTINS
            )._build_command()
            == expected
        )

    def test_full_tools_ignores_the_node_permission_settings(self, tmp_path: Path) -> None:
        """skip_permissions / ask_user_question / agent teams never reach a runner."""
        transport = _runner(
            tmp_path,
            full_tools=True,
            allowed_builtin_tools=BUILTINS,
            skip_permissions=True,
            claude_permission_mode="bypassPermissions",
            ask_user_question_enabled=True,
            agent_teams=True,
        )
        command = transport._build_command()
        assert command[command.index("--permission-mode") + 1] == "dontAsk"
        assert command.count("--permission-mode") == 1
        assert "--permission-prompt-tool" not in command
        assert transport._agent_teams is False

    def test_both_modes_are_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="exclusive"):
            _runner(
                tmp_path, read_only_mcp_only=True, full_tools=True, allowed_builtin_tools=BUILTINS
            )

    def test_full_tools_without_builtins_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="allowed_builtin_tools"):
            _runner(tmp_path, full_tools=True)


class TestSettings:
    def test_both_modes_are_refused(self) -> None:
        with pytest.raises(ValueError, match="exclusive"):
            SkuldSettings(
                claude_stream={
                    "read_only_mcp_only": True,
                    "full_tools": True,
                    "allowed_builtin_tools": ["Bash"],
                }
            )

    def test_full_tools_needs_builtins(self) -> None:
        with pytest.raises(ValueError, match="allowed_builtin_tools"):
            SkuldSettings(claude_stream={"full_tools": True})

    def test_a_transport_that_cannot_run_it_is_refused(self, tmp_path: Path) -> None:
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "full-tools", "workspace_dir": str(tmp_path)},
                transport_adapter="skuld.transports.sdk.SDKTransport",
                forge_mcp={"enabled": False},
                claude_stream={"full_tools": True, "allowed_builtin_tools": ["Bash"]},
            )
        )
        with pytest.raises(ValueError, match="cannot run it"):
            broker._create_transport()

    def test_full_tools_runs_only_the_file_servers_and_forge(self, tmp_path: Path) -> None:
        (tmp_path / "lexi-runner.mcp.json").write_text(
            json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "node"}}})
        )
        broker = Broker(
            settings=SkuldSettings(
                session={"id": "full-tools", "workspace_dir": str(tmp_path)},
                mcp_servers=[{"name": "mimir", "type": "http", "url": "http://127.0.0.1:9/mcp"}],
                claude_stream={
                    "full_tools": True,
                    "allowed_builtin_tools": ["Bash"],
                    "mcp_config_file": "lexi-runner.mcp.json",
                },
            )
        )
        assert broker._effective_mcp_server_names() == ["lexi_runner", "forge"]


@pytest.mark.asyncio
async def test_full_tools_turn_completes_on_the_fake_cli(tmp_path, fake_claude):  # noqa: F811
    """Broker settings → transport → fake CLI: a turn runs, with the full-tools flags."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "lexi-runner.mcp.json").write_text(
        json.dumps({"mcpServers": {"lexi_runner": {"type": "stdio", "command": "/usr/bin/node"}}})
    )
    harness = Harness(
        tmp_path,
        fake_claude,
        session={
            "id": "voice-runner-full-tools",
            "workspace_dir": str(workspace),
            "model": "claude-opus-5-5",
            "reasoning_effort": "medium",
        },
        ask_user_question_enabled=True,
        claude_stream={
            "full_tools": True,
            "allowed_builtin_tools": BUILTINS,
            "allowed_mcp_tools": MCP_ALLOWLIST,
            "mcp_config_file": "lexi-runner.mcp.json",
            "setting_sources": "project,local",
            "fallback_model": "claude-sonnet-5-5",
            "replay_user_messages": True,
        },
    )
    try:
        await harness.start()
        await harness.send("TOOL 0.2 run uptime", "r-uptime")
        await harness.wait_for(lambda: harness.of_type("result"), 10, "the turn")
        assert harness.of_type("result")[0][1]["result"] == "done: TOOL 0.2 run uptime"
        assert harness.frames_of("user_delivered")
        assert not harness.frames_of("user_delivery_failed")
        recorded = json.loads((fake_claude / "argv.json").read_text())
        argv = recorded["argv"]
        assert "--tools" not in argv
        assert "--strict-mcp-config" in argv
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        assert argv[argv.index("--allowedTools") + 1] == ",".join([*BUILTINS, *MCP_ALLOWLIST])
        assert recorded["env"]["ENABLE_TOOL_SEARCH"] == "false"
        mcp = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())["mcpServers"]
        assert set(mcp) == {"lexi_runner"}
        # No stdio permission peer: nothing can wait on a human answer.
        assert not [
            row for row in harness.stdin_lines() if row["line"].get("type") == "control_request"
        ]
    finally:
        await harness.stop()
