"""The ``present-file`` and ``forge-notify`` PATH shims, as the script text they install.

Both are engine-agnostic pure-stdlib python3 scripts (Claude Code, Codex, any engine
whose transport installs the shims) that call the broker's loopback routes with the
broker's per-start secret read from the 0600 file named by ``FORGE_BROKER_TOKEN_FILE``,
never from argv or the environment.

``present-file <path>`` stages a file and puts a card in the conversation
(``FORGE_PRESENT_FILE_URL``). Its request, output and exit codes without ``--notify``
are those it always had. With ``--notify "title"`` (LEX-3058) it then sends one
``milestone`` notification with that file as the primary attachment, through the same
``notify`` tool route the Forge MCP uses (``FORGE_NOTIFY_URL``).

``forge-notify`` sends a notification from a script, a cron job or an engine without
the MCP. Each ``--attach`` file is staged exactly as present-file stages it (same roots,
same refusals, same durable copy) but without a conversation card (``card: false``);
the notification that carries them is what the user sees.

Exit codes of both: 0 done, 1 refused or failed (the error is printed), 2 usage,
3 not available in this session. A refusal prints one JSON line on standard output,
``{"status": "error", "stage": "attach"|"notify", "error": {"status", "code", ...}}``,
and a human line on standard error.
"""

from niuu.domain.notifications import MAX_DETAILS_BYTES

# Shared by both scripts: the loopback secret and one JSON call.
_COMMON = r'''
import json, os, sys, urllib.error, urllib.request


def broker_headers(prog):
    out = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never from argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                out["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            print(prog + ": cannot read the broker token:", e, file=sys.stderr)
            sys.exit(3)
    return out


def call_timeout(prog):
    # forge_mcp.broker_request_timeout_s: longer than notify's slowest legal send, so a
    # send the broker still commits never reads as a timeout (a retry would send twice).
    raw = os.environ.get("FORGE_NOTIFY_TIMEOUT_S", "")
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        print(prog + ": FORGE_NOTIFY_TIMEOUT_S is not set by this session's broker",
              file=sys.stderr)
        sys.exit(3)
    return value


def post_json(url, payload, headers, timeout):
    """POST and return (http_status, parsed body); a transport failure is status None."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        return None, {"detail": str(e)}
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {"detail": raw.decode(errors="replace")}
    return status, body if isinstance(body, dict) else {"detail": body}


def http_error(status, body):
    """The broker's refusal as {status, code, detail}: coded ({code, message}) or text."""
    detail = body.get("detail")
    if isinstance(detail, dict):
        return {"status": status, "code": detail.get("code"), "detail": detail.get("message")}
    return {"status": status, "code": None, "detail": detail}


def send_notify(url, payload, headers, timeout):
    """Run the notify tool; return (result, None) or (None, error dict)."""
    status, body = post_json(url, payload, headers, timeout)
    if status is None:
        return None, {"status": None, "code": "unreachable", "detail": body.get("detail")}
    if status != 200:
        return None, http_error(status, body)
    text = "".join(
        part.get("text", "") for part in body.get("content") or [] if isinstance(part, dict)
    )
    structured = body.get("structuredContent")
    if body.get("isError"):
        error = (structured or {}).get("error") if isinstance(structured, dict) else None
        error = dict(error) if isinstance(error, dict) else {"status": None, "code": None}
        error["message"] = text
        return None, error
    return structured if isinstance(structured, dict) else {"result": text}, None


def describe(error):
    where = "HTTP " + str(error["status"]) if error.get("status") else "error"
    code = " " + error["code"] if error.get("code") else ""
    text = error.get("message") or error.get("detail") or ""
    fields = error.get("fields") or []
    if fields:
        text += " (" + "; ".join(f["field"] + ": " + f["message"] for f in fields) + ")"
    return where + code + ": " + str(text)


def print_warnings(prog, result):
    for warning in result.get("warnings") or []:
        print(prog + ": warning: " + str(warning), file=sys.stderr)
    if result.get("attachments_warning"):
        print(prog + ": warning: " + str(result["attachments_warning"]), file=sys.stderr)
'''


PRESENT_FILE_SHIM = (
    r'''#!/usr/bin/env python3
"""present-file <path> [--caption ...] [--title ...] [--notify "title" ...] — show a file to the
user in Lexi, and with --notify also send it as a notification."""
'''
    + _COMMON
    + r'''

USAGE = 'usage: present-file <path> [--caption "..."] [--title "..."]'
HELP = USAGE + """
       present-file <path> --notify "title" [--summary "..."] [--private] [--passive]
                    [--stream <s>] [--supersedes <correlation_id>] [--correlation-id <id>]

Shows the file in the user's app as a card in this conversation. With --notify, also sends
one milestone notification whose primary attachment is that file (one tap opens it):
  --summary         the notification body (one short sentence)
  --private         sensitivity=private (only when the content itself is sensitive)
  --passive         delivery=passive (routine reports, digests)
  --stream          grouping key, [a-z0-9-] up to 40 (e.g. digest)
  --correlation-id  this notification's id, so a later one can --supersedes it
  --supersedes      the correlation id of an earlier notification this one replaces
The path must be under the session workspace or your home (not /tmp).
Exit: 0 done, 1 refused or failed, 2 usage, 3 not available in this session."""
# --notify and its options: flag -> notify field.
NOTIFY_VALUES = {
    "--notify": "title",
    "--summary": "body",
    "--stream": "stream",
    "--supersedes": "supersedes",
    "--correlation-id": "correlation_id",
}
NOTIFY_SWITCHES = {"--private": ("sensitivity", "private"), "--passive": ("delivery", "passive")}


def usage_error(message):
    print("present-file: " + message + "\n" + HELP, file=sys.stderr)
    sys.exit(2)


def main() -> None:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(HELP)
        return
    path = caption = title = None
    note = {}
    i = 0
    while i < len(args):
        a = args[i]
        flag = a.split("=", 1)[0]
        if a == "--caption":
            caption = args[i + 1] if i + 1 < len(args) else None; i += 2
        elif a == "--title":
            title = args[i + 1] if i + 1 < len(args) else None; i += 2
        elif a.startswith("--caption="):
            caption = a.split("=", 1)[1]; i += 1
        elif a.startswith("--title="):
            title = a.split("=", 1)[1]; i += 1
        elif a in NOTIFY_VALUES:
            if i + 1 >= len(args):
                usage_error(a + " needs a value")
            note[NOTIFY_VALUES[a]] = args[i + 1]; i += 2
        elif flag in NOTIFY_VALUES and "=" in a:
            note[NOTIFY_VALUES[flag]] = a.split("=", 1)[1]; i += 1
        elif a in NOTIFY_SWITCHES:
            field, value = NOTIFY_SWITCHES[a]
            note[field] = value; i += 1
        else:
            path = a; i += 1
    if not path:
        print('usage: present-file <path> [--caption "..."] [--title "..."]', file=sys.stderr)
        sys.exit(2)
    if note and "title" not in note:
        usage_error('--summary, --private, --passive, --stream, --supersedes and '
                    '--correlation-id go with --notify "title"')
    if note and not note["title"].strip():
        usage_error("--notify needs a title")
    url = os.environ.get("FORGE_PRESENT_FILE_URL")
    if not url:
        print("present-file: not available in this session", file=sys.stderr)
        sys.exit(3)
    notify_url = None
    if note:
        notify_url = os.environ.get("FORGE_NOTIFY_URL")
        if not notify_url:
            print("present-file: --notify needs the Forge MCP, which this session does not "
                  "have; nothing was presented", file=sys.stderr)
            sys.exit(3)
        timeout = call_timeout("present-file")
    headers = broker_headers("present-file")
    payload = {"path": os.path.abspath(os.path.expanduser(path))}
    if caption:
        payload["caption"] = caption
    if title:
        payload["title"] = title
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            presented = r.read().decode()
    except urllib.error.HTTPError as e:
        sys.stderr.write(e.read().decode()); sys.stderr.write("\n"); sys.exit(1)
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        print("present-file:", e, file=sys.stderr); sys.exit(1)
    if notify_url is None:
        sys.stdout.write(presented); sys.stdout.write("\n")
        return
    shown = json.loads(presented)
    note["kind"] = "milestone"
    note["attachments"] = [{"file_id": shown["file_id"], "role": "primary"}]
    result, error = send_notify(notify_url, note, headers, timeout)
    if error is not None:
        print(json.dumps({**shown, "notification": {"status": "error", "error": error}}))
        print("present-file: the file was presented (" + shown["file_id"] + "; its card stays "
              "in the conversation), but the notification was NOT sent: " + describe(error)
              + ". To send only the notification, run forge-notify --kind milestone --title "
              "\"...\" --attach " + payload["path"] + " (do not present the file again).",
              file=sys.stderr)
        sys.exit(1)
    print_warnings("present-file", result)
    print(json.dumps({**shown, "notification": result}))


main()
'''
)


FORGE_NOTIFY_SHIM = (
    r'''#!/usr/bin/env python3
"""forge-notify --kind K --title T [...] — send the user a notification about this session."""
'''
    + _COMMON
    + r"""

MAX_DETAILS_BYTES = """
    + str(MAX_DETAILS_BYTES)
    + r'''
USAGE = (
    'usage: forge-notify --kind milestone|decision|attention|error|info --title "..."\n'
    '                    [--body "..."] [--details-file x.md|-] [--severity s]\n'
    '                    [--attach a.pdf --attach b.png ...] [--primary b.png]\n'
    '                    [--private] [--passive | --delivery auto|alert|passive|silent]\n'
    '                    [--stream s] [--correlation-id id] [--supersedes id]\n'
    '                    [--idempotency-key k]'
)
HELP = USAGE + """

Sends one notification about this session (inline in the conversation, in the Forge
feed and, through the user's rules, on their phone). Notify for milestones, decisions,
blockers and failures; never for progress.
  --body             one short sentence of new context
  --details-file     longer Markdown shown when the notification is opened (at most
                     """ + str(MAX_DETAILS_BYTES) + """ UTF-8 bytes; - reads standard input)
  --attach           a file to carry, repeatable, in order; the first is the primary (the
                     tap target) unless --primary names another --attach path. Paths must
                     be under the session workspace or your home (not /tmp).
  --private          sensitivity=private (only when the content itself is sensitive)
  --passive          delivery=passive; --delivery sets any level
  --stream           grouping key, [a-z0-9-] up to 40 (e.g. digest)
  --correlation-id   one incident = one id; a later notification can --supersedes it
  --idempotency-key  your own id: sending again with it returns the notification already
                     recorded instead of a second one
Questions (question=true with an ask) need the Forge MCP notify tool.
Prints the result as JSON: {notification_id, state, attachments: [...]}.
Exit: 0 sent, 1 refused or failed, 2 usage, 3 not available in this session."""
VALUES = {
    "--kind": "kind",
    "--title": "title",
    "--body": "body",
    "--severity": "severity",
    "--delivery": "delivery",
    "--stream": "stream",
    "--correlation-id": "correlation_id",
    "--supersedes": "supersedes",
    "--idempotency-key": "idempotency_key",
}


def usage_error(message):
    print(json.dumps({"status": "error", "stage": "usage", "detail": message}))
    print("forge-notify: " + message + "\n" + USAGE, file=sys.stderr)
    sys.exit(2)


def parse(args):
    note, attach = {}, []
    details_file = primary = None
    i = 0
    while i < len(args):
        a = args[i]
        flag, has_value, inline = a.partition("=")
        if a in ("-h", "--help"):
            print(HELP)
            sys.exit(0)
        if a == "--private":
            note["sensitivity"] = "private"; i += 1
            continue
        if a == "--passive":
            if note.get("delivery") not in (None, "passive"):
                usage_error("--passive and --delivery " + note["delivery"] + " disagree")
            note["delivery"] = "passive"; i += 1
            continue
        if flag not in VALUES and flag not in ("--attach", "--primary", "--details-file"):
            usage_error("unexpected argument " + repr(a))
        if has_value:
            value = inline; i += 1
        elif i + 1 < len(args):
            value = args[i + 1]; i += 2
        else:
            usage_error(flag + " needs a value")
        if flag == "--attach":
            attach.append(value)
        elif flag == "--primary":
            primary = value
        elif flag == "--details-file":
            details_file = value
        elif flag == "--delivery" and note.get("delivery") not in (None, value):
            usage_error("--passive and --delivery " + value + " disagree")
        else:
            note[VALUES[flag]] = value
    for required in ("kind", "title"):
        if not note.get(required, "").strip():
            usage_error("--" + required + " is required")
    primary_index = 0
    if primary is not None:
        wanted = os.path.abspath(os.path.expanduser(primary))
        matches = [n for n, item in enumerate(attach)
                   if os.path.abspath(os.path.expanduser(item)) == wanted]
        if not matches:
            usage_error("--primary " + repr(primary) + " must be one of the --attach paths")
        primary_index = matches[0]
    return note, attach, details_file, primary_index


def read_details(path):
    try:
        if path == "-":
            raw = sys.stdin.buffer.read()
        else:
            with open(os.path.expanduser(path), "rb") as handle:
                raw = handle.read()
    except OSError as e:
        usage_error("cannot read --details-file " + path + ": " + str(e))
    if len(raw) > MAX_DETAILS_BYTES:
        usage_error("--details-file " + path + " is " + str(len(raw)) + " bytes; details may be "
                    "at most " + str(MAX_DETAILS_BYTES) + " UTF-8 bytes. Shorten it, or attach "
                    "the full document with --attach")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        usage_error("--details-file " + path + " is not UTF-8 text")


def refuse(stage, error, extra=None):
    out = {"status": "error", "stage": stage, "error": error, **(extra or {})}
    print(json.dumps(out))
    print("forge-notify: " + stage + " refused: " + describe(error), file=sys.stderr)
    sys.exit(1)


def main():
    note, attach, details_file, primary_index = parse(sys.argv[1:])
    if details_file is not None:
        note["details"] = read_details(details_file)
    notify_url = os.environ.get("FORGE_NOTIFY_URL")
    stage_url = os.environ.get("FORGE_PRESENT_FILE_URL")
    if not notify_url or (attach and not stage_url):
        print("forge-notify: not available in this session (it needs the Forge MCP)",
              file=sys.stderr)
        sys.exit(3)
    timeout = call_timeout("forge-notify")
    paths = [os.path.abspath(os.path.expanduser(item)) for item in attach]
    for given, path in zip(attach, paths):
        # Fail before staging anything, so a typo in the second path stages nothing.
        if not os.path.isfile(path):
            refuse("attach", {"status": None, "code": "file_not_found",
                              "detail": "no such file: " + given}, {"attach": given})
    headers = broker_headers("forge-notify")
    refs = []
    for index, (given, path) in enumerate(zip(attach, paths)):
        status, body = post_json(stage_url, {"path": path, "card": False}, headers, timeout)
        if status != 200:
            error = (http_error(status, body) if status is not None
                     else {"status": None, "code": "unreachable", "detail": body.get("detail")})
            refuse("attach", error, {"attach": given, "index": index})
        role = "primary" if index == primary_index else "supporting"
        refs.append({"file_id": body["file_id"], "role": role})
    if refs:
        note["attachments"] = refs
    result, error = send_notify(notify_url, note, headers, timeout)
    if error is not None:
        refuse("notify", error)
    print_warnings("forge-notify", result)
    print(json.dumps(result))


main()
'''
)
