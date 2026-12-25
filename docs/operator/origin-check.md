# Origin check

Forge and its session brokers answer only under their own names, and only to their own
pages. One check (`niuu.origin_check`) stands before every route and every WebSocket, so a
new route has it without doing anything.

- **Name:** the `Host` of every request must be one of the server's own names. Upper and
  lower case, a final dot and the port don't matter.
- **Page:** when a request carries an `Origin`, it must be one of the server's own pages,
  with exactly the same scheme, host and port. Programs send none and are not affected.

It decides nothing about who may do what: tokens, roles and session ownership are checked
behind it as before.

## The setting

```yaml
origin_check:
  mode: report            # off | report | enforce
  own_names:
    - forge.example                 # a name this server is also reached under
    - https://pages.example:3001    # a page served from elsewhere that uses this server
```

In the environment: `ORIGIN_CHECK__MODE` and `ORIGIN_CHECK__OWN_NAMES` (comma separated).
It is read once, when the server starts.

| Mode | What happens |
|---|---|
| `off` | Nothing is checked. |
| `report` (default) | Everything is let in. A line in the log says what `enforce` would refuse. |
| `enforce` | It is refused before the body is read: 403 with a `code` and a `detail`, for a WebSocket the 403 alone. |

A broken entry in `own_names` means none of them is added; an unknown mode counts as
`report`. Either is written to the log once at the start, and the server starts all the
same. `own_names` only ever adds.

## What the server knows by itself

`localhost`, `127.0.0.1`, `[::1]`, `host.docker.internal`, the machine's host name, the
address it was told to listen on, `NIUU_SERVER_HOST`, `NIUU_SERVER_PUBLIC_HOST`,
`host_identity.tailnet_name`, the short form of these names, and the address a connection
arrives on. Its own pages are `http://<own name>:<port the connection arrived on>`.

A broker knows the local names, its machine's host name, the address a connection arrives
on, and what `own_names` adds.

Add to `own_names` what it can't know: every page behind another port or behind TLS, and
any name only a proxy in front of it uses.

## From `report` to `enforce`

1. Run with `report` for some days of normal use.
2. Look for `origin check: would refuse` in the server's log. Each line names the caller's
   address, the path and the name or page. At most three lines a minute are written for one
   caller; the rest is counted.
3. Add what is yours to `own_names`, restart, and look again.
4. Set `enforce` when only strangers are left.

A server that listens on every address (`0.0.0.0`) used to give that address to its
sessions. End sessions started before this version, or add `0.0.0.0` to `own_names`,
before `enforce`.

Forge gives the brokers it starts as processes the setting it started with itself; a
running one keeps what it has. Brokers in containers, VMs and clusters take
theirs from `SKULD__ORIGIN_CHECK__MODE` and `SKULD__ORIGIN_CHECK__OWN_NAMES`. Before
`enforce` there, add the service name Forge reaches them under.

## Where it stands

In front of the platform server, Forge, its catalogue, the Guild, the shared host and the
session brokers.

## Beside the older lists

`cors.allowed_origins` (`CORS_ORIGINS`) and the allowed origins of the Forge MCP endpoint
stay. They can only narrow what the origin check lets in, never add to it. With `enforce`,
a page that isn't in the server's own list gets no CORS answer, whatever these say.
