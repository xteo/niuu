# Forge session display names

Master LEX-3095, server slice LEX-3096. A session's `name` is its RFC 1123 handle
(`lexi-trainer`), fine for URLs, pods and commands, poor as a label. Every Forge session
can also carry an optional `display_name`, the readable name the apps show for it
("Trainer", "Health"). `name` is unchanged everywhere: it keeps its rules and its role.
Feature flag: `session_display_name: true` on `GET /api/v1/forge/feature-flags`.

## Field

Every session record (`GET /api/v1/forge/sessions`, `GET /sessions?fields=summary`,
`GET /sessions/{id}`, the `POST /sessions` and `PUT /sessions/{id}` responses) and every
`session_created` / `session_updated` frame on the fleet SSE stream
(`GET /sessions/stream`) carries `display_name`, `null` when the session has none.
Clients show `display_name` when it is set and fall back to `name` otherwise.

| Rule | |
|---|---|
| Text | Free text; case, inner spaces and Unicode kept. |
| Trim | Leading and trailing whitespace is removed before it is checked and stored. |
| Length | 1 to 40 characters after trimming. Longer is refused with 422, never cut. |
| One line | Any control character (newline, tab, escape, C1) or Unicode line/paragraph separator is refused with 422. |
| Clear | `null`, `""` or whitespace only stores `null` (no display name). |

A change of value bumps the session's `updated_at` and publishes one `session_updated`
frame carrying the new `display_name` (or `null`), so the apps refresh live. Writing the
value that is already stored moves nothing and sends no frame. A 422 changes nothing,
including the other keys of the same request.

## Writing

1. **REST, operators and the apps:** `PUT /api/v1/forge/sessions/{id}` (the existing
   `SessionUpdate`), for example `{"display_name": "Trainer"}`. Omit the key to keep the
   value; send `null` or `""` to clear it. It can travel with the other update keys
   (`name`, `model`, …); a body carrying only `display_name` changes nothing else. Open
   to operators with access to the session; session tokens stay refused on this route.
2. **REST, a session naming itself:** the key is also accepted by
   `PUT /sessions/{id}/description` (the agent's own description write, `forge:notify`,
   own session only), with the same rules.
3. **REST, a session naming another:** `PUT /sessions/{id}/display-name`
   `{"display_name": "Health" | null}` (the key is required). For operators, and for a
   session token holding the `lifecycle` grant (`forge:session:lifecycle`) on another
   session of the same owner; never on the token's own session.
4. **Forge MCP:** `describe_session({display_name})` sets or clears the caller's own
   display name (no grant). `set_session_display_name({session_id, display_name,
   instance_id?})` names another session and needs the `lifecycle` grant: renaming
   another session's shown identity is a change to its record, like starting or stopping
   it, not a message to its agent. Invalid values are refused before any write.
5. **Shell:** `forge-describe --display-name "Trainer"` (an empty value clears it).

The Guild facade forwards all three routes to the owning node unchanged; it answers 501
for `/display-name` when that node predates the route.

## Storage

Migration `000103_session_display_name` adds the nullable `sessions.display_name`
column (down drops it). Only `SessionRepository.update_description` writes it, in the
same statement that compares each sent value with the stored one. The generic `update`
never writes it and returns the stored value, so a stale in-memory `Session` can neither
overwrite nor briefly revert a fresher display name.
