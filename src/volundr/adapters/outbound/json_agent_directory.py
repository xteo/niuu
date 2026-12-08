"""The agent registry as a JSON file (LEX-3052): who titles a StandBy slide.

The file is the Lexi agent registry (``agents.json``): ``{"agents": [{"handle",
"displayName", "session", "host", "role", "aliases"}, …]}``. A session run by a
registered agent is shown under the agent's id (``handle``, the app's icon key) and
display name. The file is read again whenever it changes on disk. A file that cannot
be read or parsed raises with the setting to fix; it is never taken as "no agents".
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from volundr.domain.push_ports import AgentDirectory
from volundr.domain.standby import AgentIdentity

_SETTING = "push.gateway.live_activity.standby.agents_path"


def _text(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    return value.strip() if isinstance(value, str) else ""


def parse_agents(data: Any, *, source: str) -> dict[str, AgentIdentity]:
    """The registry's agents keyed by session name; raises ``ValueError`` when malformed."""
    agents = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, list):
        raise ValueError(f"{source} has no 'agents' list ({_SETTING})")
    by_session: dict[str, AgentIdentity] = {}
    for index, entry in enumerate(agents):
        if not isinstance(entry, dict):
            raise ValueError(f"{source}: agents[{index}] is not an object")
        handle, session = _text(entry, "handle"), _text(entry, "session")
        display = _text(entry, "displayName")
        aliases = entry.get("aliases") or []
        if not isinstance(aliases, list):
            raise ValueError(f"{source}: agents[{index}].aliases is not a list")
        alias_names = tuple(alias.strip() for alias in aliases if isinstance(alias, str))
        name = display or (alias_names[0] if alias_names else "")
        if not handle or not session or not name:
            raise ValueError(
                f"{source}: agents[{index}] needs handle, session and displayName (or an alias)"
            )
        if session in by_session:
            raise ValueError(
                f"{source}: session {session!r} belongs to both {by_session[session].agent_id!r} "
                f"and {handle!r}"
            )
        by_session[session] = AgentIdentity(
            agent_id=handle,
            display_name=name,
            session=session,
            host=_text(entry, "host") or None,
            role=_text(entry, "role"),
            aliases=alias_names,
        )
    return by_session


class JsonAgentDirectory(AgentDirectory):
    """Reads ``path`` at construction and again whenever its modification time changes."""

    def __init__(self, path: str) -> None:
        if not path:
            raise ValueError(f"{_SETTING} is empty")
        self._path = Path(path).expanduser()
        self._stamp: int | None = None
        self._agents: dict[str, AgentIdentity] = {}
        self._reload()

    def _reload(self) -> None:
        try:
            stamp = os.stat(self._path).st_mtime_ns
            if stamp == self._stamp:
                return
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"The agent registry {self._path} cannot be read ({type(exc).__name__}): "
                f"fix it, or clear {_SETTING} to title every slide by its session"
            ) from None
        self._agents = parse_agents(data, source=str(self._path))
        self._stamp = stamp

    def lookup(self, session_name: str) -> AgentIdentity | None:
        self._reload()
        return self._agents.get(session_name)
