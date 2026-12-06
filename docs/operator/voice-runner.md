# The `voiceRunner` launch spec (LEX-3002)

A Forge session created with `workload_config.launch_spec: voiceRunner` runs Claude
on the PersistentSubprocess (stream-json) transport, read-only and limited to MCP
tools. It is the harness of Lexi's fast voice runner (design LEX-3000 §1.3).
Every other session launches as before.

## Create request

```json
{
  "name": "lexi-voice-runner-g1",
  "model": "claude-opus-5-5",
  "definition": "skuldClaude",
  "source": {"type": "local_mount", "local_path": "/home/thor/lexi-voice-runner/g1"},
  "system_prompt": "<runner prompt>",
  "initial_prompt": "<warm-up>",
  "workload_config": {"reasoningEffort": "medium", "launch_spec": "voiceRunner"}
}
```

`launch_spec` may also be an object, `{"name": "voiceRunner", "allowed_mcp_tools":
[...], "mcp_config_file": "..."}`. Any other name or key is refused with 422 before
a session exists. The key lives in `workload_config`, so every restart launches the
session the same way.

## What the session gets

| | From | Default (`voice_runner` in Forge's config) |
|---|---|---|
| Transport | `voice_runner.transport_adapter` | `skuld.transports.persistent_subprocess.PersistentSubprocessTransport` |
| Built-in tools | always | none: `--tools "" --strict-mcp-config --permission-mode dontAsk`, and `ENABLE_TOOL_SEARCH=false` (ToolSearch is gone, so deferred MCP tools would be unreachable) |
| Tool allowlist | request, else `voice_runner.allowed_mcp_tools` | `mcp__lexi_runner__*`, `mcp__forge__send_message` |
| MCP servers | the file `voice_runner.mcp_config_file` in the workspace, plus Forge's own MCP | `lexi-runner.mcp.json`; a missing or empty file fails the start |
| Setting sources | `voice_runner.setting_sources` | `project,local` (no user CLAUDE.md, hooks or MCP) |
| Fallback model | `voice_runner.fallback_model` | `claude-sonnet-5-5` |
| Effort | request `reasoningEffort`, else `voice_runner.reasoning_effort` | `medium` (`--effort`) |
| Message echo | `voice_runner.replay_user_messages` | on (`--replay-user-messages`) |
| Forge MCP grants | `voice_runner.forge_mcp_grants` | `message`, so the runner's `send_message` is recorded with the runner as sender |

The broker receives these as `SKULD__TRANSPORT_ADAPTER` and `SKULD__CLAUDE_STREAM`
(`claude_stream.*` in Skuld's config). Only the local process pod manager passes
`claude_stream` today, which is where the runner lives.

## Delivery contract

Every broker-driven PersistentSubprocess session uses queued delivery:

- A send is acknowledged when the transport accepts the message, not when its turn
  ends, so a long job never runs out the broker's per-attempt delivery timeout.
- A message id is accepted once. A broker retry of an accepted message is
  acknowledged again and never written twice.
- The transport writes one message per turn, after the previous turn's `result`.
  Claude folds a line written during a running turn into that turn, so a message
  that arrives mid-turn (another session messaging the runner) waits and runs as
  its own turn.
- With the echo on, each turn starts with `user_consumed` carrying the message's
  `msg_id` and `request_id`, before any output of that turn.
- A message accepted but never finished (Claude exited, the session stopped) is
  reported as an `error` frame, `code: message_not_completed`, with the ids.

## Interrupt

Send `{"type": "interrupt"}` on the session's WebSocket (`chat_endpoint`) as the
session owner. The transport writes a stdio `control_request` (subtype
`interrupt`); Claude needs no `initialize` for it and ends the turn with a `result`
of subtype `error_during_execution`, which releases the next queued message.
Capabilities (the first `capabilities` frame, or `GET /api/capabilities` on the
broker) say `interrupt: true` and `queued_turns: true`.
