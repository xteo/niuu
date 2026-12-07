"""Tool rules of a full-tools Claude runner (LEX-3029).

Shared by Skuld's config (fail at load) and the PersistentSubprocess transport
(fail at construction), so a runner can never start with lists that widen its
built-in tools.
"""

from __future__ import annotations

MCP_TOOL_PREFIX = "mcp__"


def check_full_tools_rules(builtin_tools: list[str], mcp_tools: list[str]) -> None:
    """Refuse a full-tools runner whose tool lists could widen its built-ins.

    The built-ins become ``--tools`` and lead ``--allowedTools``; the MCP list
    must hold only ``mcp__`` rules, or a built-in named there would be allowed
    (LEX-3029 r1 H1). The lists are joined with ``,``, so no rule may hold one.
    """
    if not builtin_tools:
        raise ValueError(
            "claude_stream.full_tools needs claude_stream.allowed_builtin_tools (the "
            "built-in tools the runner may use); set it, or turn full_tools off"
        )
    bad_builtin = [
        r for r in builtin_tools if not r.strip() or r.startswith(MCP_TOOL_PREFIX) or "," in r
    ]
    if bad_builtin:
        raise ValueError(
            "claude_stream.allowed_builtin_tools takes built-in tool rules (no mcp__, no "
            f"','): not {bad_builtin}"
        )
    bad_mcp = [r for r in mcp_tools if not r.startswith(MCP_TOOL_PREFIX) or "," in r]
    if bad_mcp:
        raise ValueError(
            "claude_stream.allowed_mcp_tools takes only mcp__ rules in full_tools mode: "
            f"not {bad_mcp}"
        )


def builtin_tool_names(rules: list[str]) -> list[str]:
    """The tool names of built-in rules (``Bash(git:*)`` → ``Bash``), once each, in order."""
    names: list[str] = []
    for rule in rules:
        name = rule.split("(", 1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names
