"""The ``voiceRunner`` launch spec (LEX-3002, design LEX-3000 §1.3).

A session created with ``workload_config.launch_spec = "voiceRunner"`` runs Claude
on the PersistentSubprocess (stream-json) transport, read-only and limited to MCP
tools: no built-in tools, only the servers of the spec's MCP config file plus
Forge's own MCP, and of their tools only the allowlist. Its Forge MCP credential
carries the spec's grants (``message``), so the runner's ``send_message`` is
recorded with the runner session as the sender.

The key lives in ``workload_config`` because that is what a session keeps across
restarts: every start of the session launches it the same way.

Request shape (``launch_spec`` is the name, or an object with the name and the
two per-session overrides)::

    "workload_config": {"launch_spec": "voiceRunner", "reasoningEffort": "medium"}
    "workload_config": {"launch_spec": {"name": "voiceRunner",
                                        "allowed_mcp_tools": ["mcp__lexi_runner__*"],
                                        "mcp_config_file": "lexi-runner.mcp.json"}}

Every other value comes from Forge's ``voice_runner`` config.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

LAUNCH_SPEC_KEY = "launch_spec"
VOICE_RUNNER = "voiceRunner"
KNOWN_LAUNCH_SPECS = frozenset({VOICE_RUNNER})
_OVERRIDES = frozenset({"allowed_mcp_tools", "mcp_config_file"})


class InvalidLaunchSpecError(ValueError):
    """``workload_config.launch_spec`` names a launch shape Forge cannot give."""


@dataclass(frozen=True)
class VoiceRunnerSpec:
    """What a voiceRunner session launches with."""

    transport_adapter: str
    allowed_mcp_tools: tuple[str, ...]
    mcp_config_file: str
    setting_sources: str
    fallback_model: str
    replay_user_messages: bool
    reasoning_effort: str
    forge_mcp_grants: tuple[str, ...]

    def broker_values(self) -> dict[str, Any]:
        """The broker values (Helm-shaped) that select and configure the transport."""
        return {
            "transportAdapter": self.transport_adapter,
            "claudeStream": {
                "read_only_mcp_only": True,
                "allowed_mcp_tools": list(self.allowed_mcp_tools),
                "mcp_config_file": self.mcp_config_file,
                "setting_sources": self.setting_sources,
                "fallback_model": self.fallback_model,
                "replay_user_messages": self.replay_user_messages,
            },
        }


def requested_launch_spec(workload_config: Mapping[str, Any] | None) -> tuple[str, dict]:
    """The launch spec a ``workload_config`` names, and its overrides.

    ``("", {})`` when it names none. An unknown name or override raises
    ``ValueError``: a request that asks for a launch shape Forge cannot give
    must fail, not start a different session.
    """
    raw = (workload_config or {}).get(LAUNCH_SPEC_KEY)
    if raw is None or raw == "":
        return "", {}
    if isinstance(raw, str):
        name, overrides = raw.strip(), {}
    elif isinstance(raw, Mapping):
        name = str(raw.get("name") or "").strip()
        overrides = {key: value for key, value in raw.items() if key != "name"}
    else:
        raise InvalidLaunchSpecError(
            "workload_config.launch_spec must be a name or an object with a name"
        )
    if name not in KNOWN_LAUNCH_SPECS:
        known = ", ".join(sorted(KNOWN_LAUNCH_SPECS))
        raise InvalidLaunchSpecError(
            f"unknown workload_config.launch_spec {name!r}; known: {known}"
        )
    unknown = set(overrides) - _OVERRIDES
    if unknown:
        raise InvalidLaunchSpecError(
            f"workload_config.launch_spec {name!r} does not take {', '.join(sorted(unknown))}; "
            f"it takes {', '.join(sorted(_OVERRIDES))}"
        )
    return name, overrides


def resolve_voice_runner(
    workload_config: Mapping[str, Any] | None, defaults: VoiceRunnerSpec
) -> VoiceRunnerSpec | None:
    """The voiceRunner spec this ``workload_config`` asks for, or ``None``."""
    name, overrides = requested_launch_spec(workload_config)
    if name != VOICE_RUNNER:
        return None
    spec = defaults
    tools = overrides.get("allowed_mcp_tools")
    if tools is not None:
        if (
            isinstance(tools, str)
            or not isinstance(tools, list)
            or not tools
            or not all(isinstance(rule, str) and rule.strip() for rule in tools)
        ):
            raise InvalidLaunchSpecError(
                "launch_spec.allowed_mcp_tools must be a nonempty list of tool rules"
            )
        spec = replace(spec, allowed_mcp_tools=tuple(rule.strip() for rule in tools))
    config_file = overrides.get("mcp_config_file")
    if config_file is not None:
        if not isinstance(config_file, str) or not config_file.strip():
            raise InvalidLaunchSpecError("launch_spec.mcp_config_file must be a nonempty path")
        spec = replace(spec, mcp_config_file=config_file.strip())
    return spec


def launch_spec_grant_names(
    workload_config: Mapping[str, Any] | None, voice_runner_grants: tuple[str, ...]
) -> tuple[str, ...]:
    """The Forge MCP grants the requested launch spec carries (validates the request)."""
    name, _ = requested_launch_spec(workload_config)
    if name == VOICE_RUNNER:
        return voice_runner_grants
    return ()
