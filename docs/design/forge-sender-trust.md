# Forge sender trust: only the owner's own devices send as the owner

Status: LEX-3153, 10 Dec 2026. Branch `lex-3153-forge-sender-trust`, cut from `ba47f0fb0`.
Decision: Ledger I-304 (Damien's go, 6 Dec; relayed by Data on 10 Dec). Gap found in Steve's LEX-2976 review.

## The problem

Thor's Forge runs with the development identity (`auth.allow_anonymous_dev: true`, so
`identity.adapters.identity.AllowAllIdentityAdapter`): every request is the principal `dev-user`, the owner,
with no login. `:8080` listens on `0.0.0.0`, so anything on the tailnet, the LAN or the host itself is the
owner. Since LEX-1910 a message records its sender, but that sender comes from what the caller says:

- `POST /api/v1/forge/sessions/{id}/messages` with `"sender": "user"` or `"voice_call"`, or with no sender and
  a request id shaped like a Lexi client's (an uppercase UUID, `<13 digits>-<base36>`, `forge-ios|web|mac-…`),
  is recorded as the owner (`niuu.domain.message_sender.sender_for_request_id`);
- `POST /api/v1/forge/notifications/{id}/answer` is always the user's (`user_sender()`);
- `POST /api/v1/forge/sessions` with an `initial_prompt` and no `initial_prompt_sender` records the first turn
  unheaded, as the user's;
- the session proxy's chat WebSocket `/s/{id}/session` is stamped `owner` under dev identity, so a frame with
  `"sender": "user"`, or a client-shaped `request_id`, is the owner (`skuld.broker._browser_message_sender`);
  `steer_active_turn` reaches the model as the owner's guidance;
- the broker's room routes `/s/{id}/api/room/message` and `room/direct` record a person's turn.

A voice call (`voice_call`) counts as the owner too: it is shown and headed as "from the user by voice".

## Where a sender is decided (every path)

| Path | Who decides today | Owner when |
|---|---|---|
| REST `POST /sessions/{id}/messages` (`volundr.adapters.inbound.rest.send_session_message`) | `_named_sender`: a `forge_session` token is that session; else the body's `sender`; else `sender_for_request_id` | body says `user`/`voice_call`, or a client-shaped request id |
| REST `POST /notifications/{id}/answer` | always `user_sender()` | always |
| REST `POST /sessions` (create) | `_named_sender` on `initial_prompt_sender` | prompt with no sender, or `user`/`voice_call` |
| REST `POST /sessions/{id}/relay` (Guild, LEX-1710) | `session_sender(relayed=True)` from the attested sender | never |
| Forge MCP `send_message` (session token) | `session_sender` from the verified token | never |
| Broker `POST /api/message` (session to session, loopback guard) | posts to Forge with no sender and a uuid4 id | never (unknown) |
| WS `/s/{id}/session` via the session proxy | broker `_browser_message_sender`, owner role under dev identity | frame names `user`/`voice_call`, or a client-shaped request id |
| WS `steer_active_turn` | no sender; text goes to the model unheaded | always |
| HTTP `/s/{id}/api/room/message`, `room/direct` | `handle_human_room_message` (no sender on the turn) | always (rendered as a person) |
| Broker's own Telegram channel | `user_sender()` (`from_telegram`) | always; authenticated by Telegram, not by the network |
| Direct dial to a broker on `127.0.0.1:91xx` | broker WS with no proxy in front: loopback without `x-forwarded-for` is `owner` | as the WS row |

## The senders on Thor (code and 72 h of the live access log)

From `journalctl --user -u volundr-forge` (7–10 Dec), by peer address:

| Peer | Node | `POST …/messages` | `/s/…/session` WebSockets | `notifications/…/answer` |
|---|---|---|---|---|
| `100.66.123.128` | Thor itself (its tailnet address; `tag:agent`) | 34,286 (most are 404 retries to stopped sessions) | 797 | – |
| `127.0.0.1` | Thor itself (loopback) | 208 | – | – |
| `100.100.161.101` | KG1XMK024W, macOS, owner login, untagged | 107 | 344 | 6 |
| `100.106.104.126` | an iPhone, owner login, untagged | 20 | 68 | – |
| `100.100.77.120` | mini-m4 ("Lexi's Mac mini"), owner login, untagged | 21 | – | – |
| `100.92.69.62` | mini-m6 ("xteo's Mac mini"), owner login, untagged | 4 | – | – |

No request came from the LAN, from a tagged Horde runner, or through the web UI's nginx (`:3001`/`:3011` →
`127.0.0.1:8080` would show as `127.0.0.1` with no WebSocket; none in 72 h).

What each client sends (from its code; no test message was sent):

| Sender | Runs on → reaches Forge from | Sender it claims | Source class |
|---|---|---|---|
| Lexi iPhone / Mac app (ForgeKit) | owner devices over the tailnet | REST `sender: user`; WS `forge-ios-…` ids (owner inferred); `voice-call-ios-…` for call writes | `owner_device` |
| web-next / Lexi web SDK in a browser | the device running the browser | WS `<13 digits>-<base36>` / `forge-web-…` (owner inferred) | `owner_device` on a Mac or iPhone; `local_no_token` in a browser on Thor |
| Voice relay `forge_send_message` (agent service :9500, LEX-2976 live calls) | Thor → `100.66.123.128` (Thor's own address) | WS frame `sub_kind: voice_call`, `voice-call-<uuid>`; resends without a sender on `invalid_sender` | `local_no_token` |
| Ring memos (agent service, LEX-2976) | Thor → `127.0.0.1` | REST `sender: user` | `local_no_token` |
| Notification answers from voice (`notice-answer.ts`) | Thor → `thor.tail737f2a.ts.net` = Thor's own address | `POST …/answer` (always the user) | `local_no_token` |
| Post-call actions, automations channel, crash reporter (agent service) | Thor | no sender, non-client ids | not checked (not human) |
| Flow dispatcher, stage reconciler, summariser, guild-daily, model-probe, forge-idle-review | Thor → `127.0.0.1` | no sender; `rollout-…`, `batch-…`, `stage-…`, `guild-daily-…`, uuid4 | not checked (unknown sender) |
| mini-m6 monitors, release train alarm; mini-m4 disk guard, workspace tick | mini-m6 / mini-m4 → `thor.tail737f2a.ts.net` | no sender; `rollout-lane-stall-…`, `train-alarm-…`, `m4-disk-guard-…` | not checked (unknown sender) |
| Session to session: Forge MCP `send_message`, broker `/api/message` | any session | the session (token) / unknown | not checked |
| Guild relay from mini-m6 (`…/messages/relayed`) | mini-m6 | an attested session | not checked |
| Ad-hoc `curl` from sessions | Thor | usually none | `local_no_token` if one names `user` |

## The tailnet as Forge sees it

`tailscale whois` (LocalAPI `/localapi/v0/whois`, socket `/var/run/tailscale/tailscaled.sock`, mode 666) names
the owner login and the tags of any tailnet address; a non-tailnet address answers 404.

- The owner login is `lexi.ai.agent@gmail.com`. Untagged nodes under it: six iPhones/iPads (`localhost`), two
  NVIDIA Macs (KG1XMK024W, FQPH4RQ7V5), mini-m6, mini-m4, **and four Linux agent hosts: `grok-bot` (two),
  `lexi-grokbot`, `grokbot-user-4661101`.**
- Tagged: Thor and Spark (`tag:agent`), every Horde runner (`tag:forge-runner`), the funnel ingress nodes
  (`tag:ingress`, shared), and one iOS device tagged `tag:personal`.
- No other login has a node on this tailnet today.

So the rule "owner login, untagged" admits the grok-bot hosts as the owner's devices, and refuses the
`tag:personal` iPhone. See *Open points*.

## How a request is identified

Forge sees the TCP peer address of every request (`request.client.host`) and the address it was accepted on
(`request.scope["server"]`). Three ways to identify one:

1. **Tailscale whois on the peer address** — the login of the node's owner and its tags. Used for every tailnet
   peer. Nothing to configure on the devices; the Lexi apps keep working unchanged.
2. **A local token** — for callers on Thor itself (loopback, or Thor's own address: a peer address equal to the
   accept address). Thor's own whois is `tag:agent`, so it cannot identify a local process; any local user's
   process can reach `127.0.0.1:8080`. The caller presents the token in `x-forge-sender-token`; the token lives
   in a file of mode 600 owned by `thor`.
3. **What Forge already has** — nothing usable: the identity is allow-all; `forge_session` tokens identify a
   session, never the owner; PATs are not issued on Thor. OIDC is the real fix and remains future work.

Headers such as `Tailscale-User-Login` (set by `tailscale serve`) or `X-Forwarded-For` are not trusted: any
local process can send them to `127.0.0.1:8080`. Two layers keep the peer the socket's:

- Forge's root server runs uvicorn with `proxy_headers=False` (`niuu.server_config.uvicorn_config`). uvicorn's
  default rewrites a loopback caller's address from its `X-Forwarded-For`, which would let any local process pass
  as an owner device. **The live launcher `~/repos/niuu/start_platform.py` (outside git) builds its own
  `uvicorn.Config` and needs the same change** (`proxy_headers=False`).
- Whatever the launcher does, a request carrying `X-Forwarded-For`, `Forwarded` or `X-Real-IP` is `forwarded`:
  the device behind it is unknowable. It is identified only by the local token, presented through a proxy on
  this host (the socket peer is loopback or this host's own address). Forge's internal credential is never
  accepted on it, and no token from a non-local peer is. Requests through the nginx web-UI proxies (`:3001`,
  `:8070`) are therefore unidentified unless they carry the local token.

## Design

`niuu.domain.services.sender_trust.SenderTrust` classifies a request into one source class:

| Class | Meaning | Owner? |
|---|---|---|
| `owner_device` | tailnet peer, whois login in `owner_logins`, no tag | yes |
| `local_token` | loopback or Thor's own address, presenting the token | yes |
| `forge_internal` | Forge's own delivery hop (below), from this host | yes |
| `local_no_token` | loopback or own address, no token or a wrong one | no |
| `forwarded` | carries a forwarding header, without the local token from a local peer | no |
| `tailnet_other_login` | tailnet peer of another login (also a node shared in) | no |
| `tailnet_tagged` | tailnet peer with a tag, whatever its owner | no |
| `lan` | RFC 1918 / link-local address no tailnet node has | no |
| `no_whois` | any other address | no |
| `whois_unanswered` | whois failed (socket gone, timeout, bad answer, any error) | no |

"Local" is always the socket peer: a loopback address, or the address the request was accepted on (this host's
own address; only a process on this host can connect from it). Thor's local sessions have a `chat_endpoint` on
Thor's tailnet origin, so Forge's own hops arrive from that address, not from loopback.

**Forge's own hop.** A REST message (and a notification answer) is checked at the REST entry, then Forge
delivers it over the session's chat WebSocket, through the session proxy, as a client on Thor. That hop presents
a per-process credential (`SenderTrust.internal_token`, random at startup, never stored or logged) in
`x-forge-sender-token`; the proxy accepts it only from a local peer without a forwarding header, so the sender
REST decided stands. The same credential is presented on Forge's other relays through the proxy: the REST
help-answer route (`POST /sessions/{id}/help/requests/{rid}/answer`, which now judges the caller at its entry
first) and the room relay for Telegram and communication ingress (`SkuldRoomAdapter`). Forge sends it only to a
destination on this host (`niuu.adapters.local_host.is_this_host`: every resolved address is loopback or held by
this machine), never through the OpenShell gateway or to a pod or another node. The websockets library's DEBUG
handshake lines are redacted (`HeaderLogRedactionFilter`), so the credential never reaches a log.

Only a human sender (`user`, `voice_call`) is checked; automations, sessions and unknown senders pass
unchanged. Config (`sender_trust`, in the Forge config file):

```yaml
sender_trust:
  mode: log                      # off (default) | log | enforce
  owner_logins: [lexi.ai.agent@gmail.com]
  local_token_file: ~/.config/niuu-forge-thor/sender-token   # mode 600; empty = no local caller is the owner
  peer_identity:                 # default shown
    adapter: niuu.adapters.tailscale_whois.TailscaleLocalApiWhois
    kwargs: {socket_path: /var/run/tailscale/tailscaled.sock, timeout_seconds: 2.0}
```

Startup fails when `mode` is `log`/`enforce` and `owner_logins` is empty, or the token file is missing, empty,
not `thor`'s, or readable by group/others.

### Per path: refuse or record

| Path | Unidentified source under `enforce` | Why |
|---|---|---|
| `POST …/messages`, sender **named** `user`/`voice_call` | **refuse 403** `unidentified_sender` | the caller asked to be the owner; a silent demotion would hide it, and it can send `automation` |
| `POST …/messages`, owner only **inferred** from a client-shaped request id | **record** as unidentified (`[Message from an unidentified sender …]`) | the inference was a transition guess; the message still arrives, headed |
| `POST /notifications/{id}/answer` | **refuse 403**, before anything is recorded | an answer closes the question on every device; it is the user's or nothing |
| `POST /sessions` with `initial_prompt` and no sender | **record** the prompt as unidentified | same as an inferred owner |
| `POST /sessions` with `initial_prompt_sender: user/voice_call` | **refuse 403** | named |
| WS `/s/{id}/session` frame, owner **named** | **refuse** (`invalid_sender` error frame) | named |
| WS frame, owner **inferred** from request id | **record** as unidentified | inferred |
| WS `steer_active_turn` with text | **refuse** | text reaches the model as the owner's, and has no sender to demote |
| HTTP `/s/{id}/api/room/message`, `room/direct` | **refuse 403** | the turn has no sender field to demote |
| WS `directed_message`, and plain chat routed to a room's default target | **refuse** (`invalid_sender`) | same as the HTTP room routes |
| WS `ask_user_answer`, HTTP `/s/{id}/api/help/requests/{id}/answer` | **refuse** (`invalid_sender` / 403) | an answer is the owner's or nothing |
| `POST /sessions` of a `ravn_flock` with no prompt (its `initiative_context` becomes the first message) | as `initial_prompt` above | it is the effective first prompt |

The session proxy classifies a chat WebSocket once, at connect, and a room-message POST per request, and stamps
`x-niuu-sender-trust: log|demote` with `x-niuu-sender-source: <class> <peer>` on the broker leg. A client's own
copies of those headers, and of `x-forge-sender-token`, are never forwarded. The broker applies the stamp to
every message on that connection. A whois that cannot answer is an error line and the source
`whois_unanswered`: the connection stays open (reading and controls keep working), and under `enforce` its
human senders are refused or demoted like any other unidentified source; under `log` nothing changes.

### Dry run (`log`)

`log` changes nothing. Each message `enforce` would demote or refuse writes one line:

```
sender_trust log: enforce would not record this user sender as the owner (source=local_no_token peer=127.0.0.1 path=messages)
```

On the broker leg the line carries `source=<class> <peer> path=ws/session` (or `room/message`, `ws/steer`) in
the session's broker log. Switch to `enforce` once the lines list only senders that will be changed.

## What each sender needs under `enforce`

- **Lexi iPhone and Mac apps, browsers on the owner's devices:** nothing. They are `owner_device`.
- **The agent service on :9500 (lexi-frontend `services/lexi-agent-service`)** must present the token, or its
  owner messages are refused or demoted under `enforce`: voice-call frames (`tools/forge/helpers.ts`, the WS
  `headers` of the chat socket), ring memos (`memory-plane/forge.ts`) and voice answers to notifications
  (`tools/forge/notice-answer.ts`) each add `x-forge-sender-token`, read from a mode-600 file whose path is in
  the service's config. That change lives in the lexi-frontend repo; until it is live, Thor stays in `log`.
  Without it: a live call's frame is refused, the service resends without a sender, and the turn is recorded as
  an unidentified sender; ring memos and voice answers get 403.
- **The dispatcher, the stage and summary jobs, guild-daily, model-probe, idle review, the mini-m6/m4 monitors,
  post-call actions, automations and the crash reporter:** nothing. None claims the owner.
- **Sessions, the Forge MCP and the Guild relay:** nothing. Their senders are sessions.
- **A browser on Thor itself** (web UI through nginx): its messages are recorded as unidentified. None in 72 h.
- **Any script that posts `"sender": "user"` from Thor:** send `automation`, or present the token.

Order: deploy with `log`, ship the agent-service token change, read a day of `sender_trust log:` lines (they
should be gone for the agent service and list nothing else wanted), then switch to `enforce`.

## Not covered (gaps left as they are)

- **A direct dial to a broker port** (`127.0.0.1:91xx`) skips Forge and the proxy: a local process can still post
  as the owner there. Closing it needs a per-broker secret that Forge mints at launch and passes to the broker
  (its environment, or a mode-600 file), that the proxy presents on every broker leg, and that the broker
  requires once sender trust is active, stamping `demote` on any connection or request without it. Forge holds no
  such secret today (the broker's own `FORGE_BROKER_TOKEN_FILE` secret is for its child processes and Forge
  never sees it), so this is a follow-up.
- **Owner controls other than messages and answers** over the chat WebSocket from any reachable peer:
  permission answers, `terminal_input`, interrupts, model changes, slash commands, `publish_event`. They act as
  the owner but record no sender. Out of this ticket's scope (attribution); the same stamp could gate them.
- **The Telegram channel** stays the owner's: it is authenticated by Telegram, not by the network.
- **mini-m6 and other Forges** keep `off` until configured; this branch only adds the switch.

## Open points for Damien

1. The four grok-bot Linux hosts are untagged nodes under the owner login, so they count as the owner's
   devices. Tagging them (e.g. `tag:agent`) would make them unidentified; leaving them means they can send as
   the owner.
2. The `tag:personal` iOS device is refused because it is tagged. If it is Damien's, untag it or it sends as an
   unidentified sender.
