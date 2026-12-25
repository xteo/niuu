"""The broker as the Forge MCP host: its own session's environment and notifications."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from niuu.build_identity import build_identity
from niuu.domain.artifact_reports import ArtifactReport, build_report_turn
from niuu.domain.notifications import (
    STORAGE_FULL_CODE,
    STORAGE_FULL_NOTE,
    NotificationAttachmentRef,
    NotificationDraft,
    build_notification_turn,
    legacy_file_ids,
)
from niuu.domain.presented_files import PRESENTED_FILE_ID_PATTERN
from niuu.domain.services.forge_session_token import SESSION_ID_CLAIM
from niuu.domain.session_icon import ICON_MAX_INPUT_BYTES
from niuu.forge_mcp.credentials import is_forge_session_claims, token_scopes, unverified_claims
from niuu.forge_mcp.models import ForgeApiError
from niuu.forge_mcp.ports import ForgeClient, ForgeMcpHost
from skuld.conversation_models import ConversationTurn, turn_record
from skuld.path_security import UnsafePathError, resolve_contained_path
from skuld.presented_durable import (
    PresentedFileQuotaRefusedError,
    durable_record,
    is_refused,
    pending_record,
    upload_presented_file,
)

if TYPE_CHECKING:
    from skuld.broker import Broker

logger = logging.getLogger(__name__)

_PRESENTED_FILE_ID = re.compile(PRESENTED_FILE_ID_PATTERN)
NOTIFICATION_TURN_PREFIX = "nt_"
REPORT_TURN_PREFIX = "ar_"
STATE_COMMITTED = "committed"
STATE_PENDING = "pending"
#: An earlier notify with the same idempotency_key already recorded this one (LEX-3058).
STATE_DUPLICATE = "duplicate"
#: What the sender gets back per attachment (LEX-3057).
_RECEIPT_KEYS = ("index", "file_id", "kind", "mime", "size", "sha256", "state")
ATTACHMENTS_OFF_WARNING = (
    "attachments were not kept: this Forge has them turned off "
    "(notifications.attachments.enabled=false); the notification was sent without them"
)

# Transport adapter module → engine name reported to the model.
_ENGINE_BY_MODULE = {
    "skuld.transports.tmux_interactive": "claude",
    "skuld.transports.sdk": "claude",
    "skuld.transports.sdk_websocket": "claude",
    "skuld.transports.subprocess": "claude",
    "skuld.transports.persistent_subprocess": "claude",
    "skuld.transports.remote_control": "claude",
    "skuld.transports.codex": "codex",
    "skuld.transports.codex_ws": "codex",
    "skuld.transports.grok": "grok",
    "skuld.transports.grok_build": "grok-build",
    "skuld.transports.tmux_agy": "agy",
    "skuld.transports.opencode": "opencode",
    "skuld.transports.muse": "muse",
    "skuld.transports.pi": "pi",
    "skuld.transports.dsh": "dsh",
}


def forge_credential(token: str) -> dict[str, Any]:
    """What credential the MCP's Forge calls use; never the token itself."""
    claims = unverified_claims(token)
    if not is_forge_session_claims(claims):
        return {"kind": "broker", "note": "no session token; the broker's own credential"}
    expires = claims.get("exp")
    return {
        "kind": "forge_session",
        "session_id": claims.get(SESSION_ID_CLAIM),
        "scopes": list(token_scopes(claims)),
        "expires_at": (
            datetime.fromtimestamp(int(expires), UTC).isoformat()
            if isinstance(expires, int | float)
            else None
        ),
    }


def engine_for_adapter(adapter_path: str) -> str:
    module = adapter_path.rsplit(".", 1)[0]
    return _ENGINE_BY_MODULE.get(module, module.rsplit(".", 1)[-1])


def new_notification_turn_id() -> str:
    return f"{NOTIFICATION_TURN_PREFIX}{uuid.uuid4().hex}"


def keyed_notification_turn_id(session_id: str, idempotency_key: str) -> str:
    """The turn id a keyed notify always gets, so a retry finds what it recorded.

    The notification id derives from the turn id, so Forge's projection dedupes a
    retry too.
    """
    name = f"forge-notify:{session_id}:{idempotency_key}"
    return f"{NOTIFICATION_TURN_PREFIX}{uuid.uuid5(uuid.NAMESPACE_URL, name).hex}"


def keyed_attachment_file_id(session_id: str, idempotency_key: str, index: int) -> str:
    """The presented-file id attachment ``index`` of a keyed notify always gets.

    ``forge-notify --idempotency-key`` stages under it, so a retry reuses the copy the
    first try staged instead of leaving another one behind (LEX-3058 r1).
    """
    name = f"forge-notify-attachment:{session_id}:{idempotency_key}:{index}"
    return f"pf_{uuid.uuid5(uuid.NAMESPACE_URL, name).hex}"


@dataclass
class _KeyedSend:
    """A keyed notify Forge accepted (``stored``) or may still accept (``receipt``)."""

    result: dict[str, Any]
    receipt: asyncio.Future[bool] | None
    stored: bool
    #: The log entry; its number can still change until Forge stores it.
    entry: dict[str, Any] | None = None


class BrokerForgeMcpHost(ForgeMcpHost):
    """Environment and notify for the broker's own session."""

    def __init__(self, broker: Broker, client: ForgeClient) -> None:
        self._broker = broker
        self._client = client
        # One lock per idempotency key (by its turn id), held only by sends of that
        # key: two concurrent retries of one key cannot both send, and unrelated keys
        # never wait for each other's uploads. Value: (lock, holders and waiters).
        self._key_locks: dict[str, tuple[asyncio.Lock, int]] = {}
        # What each keyed send of this broker's lifetime got back, by turn id, and the
        # keyed turns whose log entry Forge refused (sent again on a retry).
        self._keyed_sends: dict[str, _KeyedSend] = {}
        self._keyed_refused: set[str] = set()

    @property
    def session_id(self) -> str | None:
        return str(self._broker.session_id)

    async def environment(self) -> dict[str, Any]:
        broker = self._broker
        settings = broker._settings
        environment: dict[str, Any] = {
            "session": {"id": str(broker.session_id), "name": settings.session.name},
            "node": {"hostname": socket.gethostname()},
            "workspace": broker.workspace_dir,
            "engine": engine_for_adapter(settings.transport_adapter),
            "transport": settings.transport_adapter.rsplit(".", 1)[-1],
            "model": broker.model,
            "reasoning_effort": settings.session.reasoning_effort or None,
            "forge_url": broker.volundr_api_url or None,
            "runtime": build_identity(),
            "mcp_servers": broker._effective_mcp_server_names(),
            "skills": broker._materialized_skill_names(),
            "present_file": True,
            "durable_log": bool(settings.event_log_enabled and broker.volundr_api_url),
            "forge_credential": forge_credential(settings.forge_mcp.token),
        }
        environment.update(await self._forge_view())
        return environment

    async def _forge_view(self) -> dict[str, Any]:
        """Project and Guild instance come from Forge's session row, not local config."""
        if not self._broker.volundr_api_url:
            return {"project_id": None, "instance_id": None, "forge_reachable": False}
        try:
            session = await self._client.get_session(str(self._broker.session_id), instance_id=None)
        except ForgeApiError as exc:
            return {
                "project_id": None,
                "instance_id": None,
                "forge_reachable": exc.status is not None,
                "forge_error": exc.detail,
            }
        coordination = session.get("coordination")
        coordination = coordination if isinstance(coordination, dict) else {}
        return {
            "project_id": coordination.get("project_id"),
            "project_role": coordination.get("role"),
            "parent": coordination.get("parent") or None,
            "instance_id": session.get("instance_id"),
            "forge_reachable": True,
        }

    async def notify(
        self, draft: NotificationDraft, *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        broker = self._broker
        if not (broker._settings.event_log_enabled and broker.volundr_api_url):
            raise ForgeApiError(
                "this session has no durable Forge log (volundr_api_url unset or "
                "event_log_enabled=false), so a notification could never reach Forge",
                status=503,
            )
        if idempotency_key is None:
            return await self._record(draft, new_notification_turn_id())
        turn_id = keyed_notification_turn_id(str(broker.session_id), idempotency_key)
        async with self._key_lock(turn_id):
            earlier = await self._earlier_send(turn_id)
            if earlier is not None:
                return earlier
            # Nothing Forge holds: a turn an earlier try left in this session only (its
            # log entry refused or dropped) is replaced by this one, under the same id.
            self._drop_local_turn(turn_id)
            return await self._record(draft, turn_id, keyed=True)

    async def notify_storage_full(
        self, draft: NotificationDraft, *, detail: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Send ``draft`` text-only because staging its files was refused: the store is full.

        The ``forge-notify --attach`` and ``present-file --notify`` shims stage their files
        before they call ``notify``; a 507 ``storage_full`` there lands here (design §10,
        LEX-3065 r2), so the shell path sends exactly what the tool path sends on the same
        refusal: the body note, no file, and ``attachments_error_code``.
        """
        if not (self._broker._settings.event_log_enabled and self._broker.volundr_api_url):
            raise ForgeApiError(
                "this session has no durable Forge log (volundr_api_url unset or "
                "event_log_enabled=false), so a notification could never reach Forge",
                status=503,
            )
        if idempotency_key is None:
            return await self._record(draft, new_notification_turn_id(), storage_full=detail)
        turn_id = keyed_notification_turn_id(str(self._broker.session_id), idempotency_key)
        async with self._key_lock(turn_id):
            earlier = await self._earlier_send(turn_id)
            if earlier is not None:
                return earlier
            self._drop_local_turn(turn_id)
            return await self._record(draft, turn_id, keyed=True, storage_full=detail)

    async def keyed_send(self, idempotency_key: str) -> dict[str, Any] | None:
        """What Forge has (or may still get) for this key, or ``None`` if nothing.

        The forge-notify staging route asks before refusing changed bytes under a key:
        a key Forge already stored answers ``duplicate``, never "use a new key".
        """
        turn_id = keyed_notification_turn_id(str(self._broker.session_id), idempotency_key)
        async with self._key_lock(turn_id):
            return await self._earlier_send(turn_id)

    @asynccontextmanager
    async def _key_lock(self, turn_id: str) -> AsyncIterator[None]:
        lock, users = self._key_locks.get(turn_id, (asyncio.Lock(), 0))
        self._key_locks[turn_id] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._key_locks[turn_id]
            if users == 1:
                del self._key_locks[turn_id]
            else:
                self._key_locks[turn_id] = (lock, users - 1)

    async def _earlier_send(self, turn_id: str) -> dict[str, Any] | None:
        """What an earlier send of this key got, when Forge has or may get it.

        Only Forge's word counts, never the local history: a send whose log entry was
        refused or dropped is in this session's history but not on Forge, and answers
        ``None`` so it is sent again. A send still unconfirmed after
        ``forge_mcp.notify_confirm_timeout_s`` answers ``pending`` again.
        """
        if turn_id in self._keyed_refused:
            return None
        sent = self._keyed_sends.get(turn_id)
        if sent is None:
            return await self._forge_copy(turn_id)
        if not sent.stored and sent.receipt is not None:
            stored = await self._broker._await_event_log_receipt(
                sent.receipt, self._broker._settings.forge_mcp.notify_confirm_timeout_s
            )
            if stored is None:
                return {**sent.result, "state": STATE_PENDING}
            if stored is False:
                del self._keyed_sends[turn_id]
                self._keyed_refused.add(turn_id)
                return None
            sent.stored = True
            if sent.entry is not None:
                sent.result["session_seq"] = sent.entry["seq"]
        return {**sent.result, "state": STATE_DUPLICATE}

    async def _forge_copy(self, turn_id: str) -> dict[str, Any] | None:
        """Ask Forge for a keyed send this broker has no outcome for (it restarted).

        A key with no turn in the session history was never sent from this session.
        """
        notification = self._local_notification(turn_id)
        if notification is None:
            return None
        notification_id = str(notification.get("notification_id") or "")
        try:
            feed = await self._client.list_notifications(
                {"ids": notification_id, "session_id": str(self._broker.session_id)}
            )
        except ForgeApiError as exc:
            raise ForgeApiError(
                "could not ask Forge whether the earlier send of this idempotency_key "
                f"reached it, so nothing was sent: {exc.detail}",
                status=exc.status,
                code=exc.code,
            ) from None
        items = [item for item in feed.get("items") or [] if str(item.get("id")) == notification_id]
        if not items:
            return None
        file_ids = [ref.get("file_id") for ref in notification.get("attachments") or []]
        attachments = []
        for item in items[0].get("attachments") or []:
            index = item.get("index")
            receipt = {key: item.get(key) for key in _RECEIPT_KEYS}
            file_id = file_ids[index] if isinstance(index, int) and index < len(file_ids) else None
            receipt["file_id"] = file_id
            # The feed does not carry the checksum; the staged copy holds the same bytes.
            receipt["sha256"] = await asyncio.to_thread(self._staged_sha256, file_id)
            attachments.append(receipt)
        result = {
            "notification_id": notification_id,
            "turn_id": turn_id,
            "session_seq": items[0].get("session_seq"),
            "state": STATE_COMMITTED,
            "attachments": attachments,
        }
        self._keyed_sends[turn_id] = _KeyedSend(result=result, receipt=None, stored=True)
        return {**result, "state": STATE_DUPLICATE}

    def _staged_sha256(self, file_id: str | None) -> str | None:
        """The checksum of this session's staged copy of ``file_id`` (``None`` without one)."""
        if not file_id or not _PRESENTED_FILE_ID.fullmatch(file_id):
            return None
        root = Path(self._broker._settings.presented_files_path).expanduser()
        try:
            staged = resolve_contained_path(root, f"{file_id}/content", strict=True)
            with staged.open("rb") as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        except (OSError, UnsafePathError):
            return None

    def _local_notification(self, turn_id: str) -> dict[str, Any] | None:
        for turn in reversed(self._broker._conversation_turns):
            if turn.id == turn_id and turn.parts:
                return turn.parts[0].get("input") or {}
        return None

    def _drop_local_turn(self, turn_id: str) -> None:
        broker = self._broker
        kept = [turn for turn in broker._conversation_turns if turn.id != turn_id]
        if len(kept) != len(broker._conversation_turns):
            broker._conversation_turns = kept
            broker._projection_copy.drop()
            broker._save_conversation_history()

    async def _record(
        self,
        draft: NotificationDraft,
        turn_id: str,
        *,
        keyed: bool = False,
        storage_full: str | None = None,
    ) -> dict[str, Any]:
        broker = self._broker
        if storage_full is None:
            draft, receipts, warning = await self._stage_attachments(draft)
        else:
            draft, receipts, warning = _text_only(draft, storage_full)
        created_at = datetime.now(UTC).isoformat()
        turn = ConversationTurn(
            **build_notification_turn(
                draft,
                turn_id=turn_id,
                session_id=str(broker.session_id),
                created_at=created_at,
            )
        )
        # Same durable path as present-file: history + durable log first, then live.
        self._keyed_refused.discard(turn_id)
        entry = broker._append_turn(turn)
        if entry is None:
            if keyed:
                self._keyed_refused.add(turn_id)
            raise ForgeApiError("the durable log refused the notification turn", status=503)
        receipt = broker._watch_event_log_entry(entry)
        await broker._channels.broadcast({"type": "conversation.turn", "turn": turn_record(turn)})
        stored = await broker._await_event_log_receipt(
            receipt, broker._settings.forge_mcp.notify_confirm_timeout_s
        )
        if stored is False:
            if keyed:
                self._keyed_refused.add(turn_id)
            raise ForgeApiError(
                "the notification's log entry was not stored (dropped while Forge was "
                "unreachable, or its sequence conflicted); it is visible in this session only",
                status=409,
            )
        notification = turn.parts[0]["input"]
        result: dict[str, Any] = {
            "notification_id": notification["notification_id"],
            "turn_id": turn_id,
            "session_seq": entry["seq"],
            "state": STATE_COMMITTED if stored else STATE_PENDING,
            "attachments": receipts,
        }
        if warning:
            result["attachments_warning"] = warning
            if warning.startswith(f"{STORAGE_FULL_CODE}:"):
                result["attachments_error_code"] = STORAGE_FULL_CODE
        if keyed:
            self._keyed_sends[turn_id] = _KeyedSend(
                result=dict(result), receipt=receipt, stored=bool(stored), entry=entry
            )
        return result

    async def _stage_attachments(
        self, draft: NotificationDraft
    ) -> tuple[NotificationDraft, list[dict[str, Any]], str | None]:
        """Hand the attachments to Forge before the turn is written (LEX-3057).

        Every ``file_id`` must be durable on Forge first; Forge then checks sizes,
        copies ``url``s and pins everything. A refusal raises here, so nothing is
        written. The turn names only the ``file_id``s Forge now keeps.
        """
        if not draft.attachments:
            return draft, [], await self._ensure_legacy_durable(draft)
        budget = self._broker._settings.forge_mcp.attachments_timeout_s
        try:
            # One deadline for the uploads and Forge's check, so the tool call (whose
            # own timeout, forge_mcp.broker_request_timeout_s, is longer) never gives
            # up on a send the broker then commits.
            async with asyncio.timeout(budget):
                for ref in draft.attachments:
                    if ref.file_id is not None:
                        await self._ensure_durable(ref.file_id)
                staged = await self._client.stage_notification_attachments(
                    str(self._broker.session_id),
                    [ref.wire() for ref in draft.attachments],
                    timeout_s=budget,
                )
        except TimeoutError:
            raise ForgeApiError(
                f"the attachments were not ready within {budget:g} s "
                "(forge_mcp.attachments_timeout_s); nothing was sent. Send again, with "
                "smaller files or fewer url attachments",
                status=504,
            ) from None
        except ForgeApiError as exc:
            if exc.code != STORAGE_FULL_CODE:
                raise
            # Design §10 (LEX-3065): a full store sends the notification text-only,
            # saying so; the caller still learns storage_full from the warning.
            return _text_only(draft, str(exc.detail))
        if not staged.get("enabled"):
            return draft.model_copy(update={"attachments": None}), [], ATTACHMENTS_OFF_WARNING
        items = staged.get("attachments")
        if not isinstance(items, list) or len(items) != len(draft.attachments):
            raise ForgeApiError("Forge answered the attachment check in an unexpected shape")
        refs = [
            NotificationAttachmentRef(
                file_id=item["file_id"],
                role=item["role"],
                label=item.get("label"),
                alt=item.get("alt"),
            )
            for item in items
        ]
        receipts = [{key: item.get(key) for key in _RECEIPT_KEYS} for item in items]
        return draft.model_copy(update={"attachments": refs}), receipts, None

    async def _ensure_legacy_durable(self, draft: NotificationDraft) -> str | None:
        """Hand Forge the files an old-shape notify names (``image.file_id``, file links).

        Forge lists them as the notification's attachments, so they must be durable
        before the turn is projected: an upload still retrying in the background would
        record them missing. An old call never fails on this: what cannot be made
        durable within ``presented_durable.inline_upload_timeout_seconds`` is named in
        the returned warning, and the image itself still arrives as before.
        """
        file_ids = legacy_file_ids(draft)
        if not file_ids:
            return None
        wait = self._broker._settings.presented_durable.inline_upload_timeout_seconds
        if not await self._forge_keeps_attachments(wait):
            # Forge records no attachment for an old call: it behaves exactly as
            # before attachments, with no wait and no warning (LEX-3057 r2).
            return None
        problems: list[str] = []
        try:
            async with asyncio.timeout(wait):
                for file_id in file_ids:
                    try:
                        await self._ensure_durable(file_id, timeout=wait)
                    except ForgeApiError as exc:
                        problems.append(f"{file_id}: {exc.detail}")
        except TimeoutError:
            problems.append(
                f"not durable on Forge within {wait:g} s "
                "(presented_durable.inline_upload_timeout_seconds)"
            )
        if not problems:
            return None
        return (
            "the notification was sent, but Forge could not keep a durable copy of "
            + "; ".join(problems)
            + ". Its attachment entry for that file is recorded missing; the image and "
            "links are shown as before"
        )

    async def _forge_keeps_attachments(self, wait: float) -> bool:
        """Whether Forge lists an old call's files as attachments (its flag is on).

        Asked with an empty staging call, which stages nothing. A Forge without the
        route (older) or with the flag off answers no; so does a Forge that does not
        answer within ``wait``, where the old call goes on as it always did.
        """
        try:
            async with asyncio.timeout(wait):
                answer = await self._client.stage_notification_attachments(
                    str(self._broker.session_id), [], timeout_s=wait
                )
        except (ForgeApiError, TimeoutError) as exc:
            logger.info("Forge keeps no attachments for old-shape notify calls: %s", exc)
            return False
        return bool(answer.get("enabled"))

    async def _ensure_durable(self, file_id: str, *, timeout: float | None = None) -> None:
        """Make sure Forge holds its durable copy of a presented file (F2) now."""
        root = Path(self._broker._settings.presented_files_path).expanduser()
        try:
            staged = resolve_contained_path(root, f"{file_id}/content", strict=True)
        except (OSError, UnsafePathError):
            raise ForgeApiError(
                f"no presented file {file_id} in this session; present the file with "
                "present-file first and attach the file_id it returned",
                status=404,
            ) from None
        if durable_record(staged) is not None:
            return
        if is_refused(staged):
            raise ForgeApiError(
                f"Forge refused to keep presented file {file_id} (see present-file's "
                "error); it cannot be attached",
                status=409,
            )
        record = pending_record(staged)
        if record is None:
            raise ForgeApiError(
                f"presented file {file_id} was staged without its upload record, so Forge "
                "never got a durable copy; present the file again and attach the new file_id",
                status=409,
            )
        try:
            receipt = await upload_presented_file(
                self._broker,
                file_id,
                staged,
                name=record["name"],
                mime=record["mime"],
                timeout=timeout,
            )
        except PresentedFileQuotaRefusedError as exc:
            raise ForgeApiError(
                f"{STORAGE_FULL_CODE}: {exc}", status=507, code=STORAGE_FULL_CODE
            ) from exc
        if receipt is None:
            raise ForgeApiError(
                f"could not hand presented file {file_id} to Forge yet; send the "
                "notification again shortly",
                status=503,
            )

    async def read_icon_file(self, path: str) -> bytes:
        """Read an icon image from this session's workspace or home (like present-file)."""
        broker = self._broker
        roots = {
            "workspace": os.path.realpath(os.path.abspath(broker.workspace_dir)),
            "home": os.path.realpath(os.path.abspath(broker._settings.home_path)),
        }
        candidate = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
        if not any(
            candidate == root or candidate.startswith(root.rstrip(os.sep) + os.sep)
            for root in roots.values()
        ):
            raise ForgeApiError(
                "path is outside the session roots: set_session_icon reads files under the "
                f"session workspace ({roots['workspace']}) or home ({roots['home']}). Copy "
                "the image there first, e.g. mkdir -p ~/tmp && cp /tmp/icon.png ~/tmp/",
                status=400,
            )
        source = Path(candidate)
        if not source.is_file():
            raise ForgeApiError(f"no such file: {path}", status=404)
        size = source.stat().st_size
        if size > ICON_MAX_INPUT_BYTES:
            raise ForgeApiError(
                f"icon is {size} bytes; the limit is {ICON_MAX_INPUT_BYTES} bytes (2 MiB). "
                "Send a smaller image.",
                status=413,
            )
        return await asyncio.to_thread(source.read_bytes)

    async def read_presented_file(self, file_id: str) -> bytes:
        """Read the copy present-file staged for ``file_id`` in this session."""
        if not _PRESENTED_FILE_ID.fullmatch(file_id):
            raise ForgeApiError("file_id is not a present-file id (pf_ + 32 hex)", status=400)
        root = Path(self._broker._settings.presented_files_path).expanduser()
        try:
            staged = resolve_contained_path(root, f"{file_id}/content", strict=True)
        except (OSError, UnsafePathError):
            raise ForgeApiError(
                f"no presented file {file_id} in this session; present the image with "
                "present-file first, or pass its path",
                status=404,
            ) from None
        if not staged.is_file():
            raise ForgeApiError(f"presented file {file_id} is no longer available", status=410)
        size = staged.stat().st_size
        if size > ICON_MAX_INPUT_BYTES:
            raise ForgeApiError(
                f"icon is {size} bytes; the limit is {ICON_MAX_INPUT_BYTES} bytes (2 MiB). "
                "Send a smaller image.",
                status=413,
            )
        return await asyncio.to_thread(staged.read_bytes)

    async def report_artifact(self, report: ArtifactReport) -> dict[str, Any]:
        """Append the report's durable turn; Forge's artifact projector records it (F1)."""
        broker = self._broker
        if not (broker._settings.event_log_enabled and broker.volundr_api_url):
            raise ForgeApiError(
                "this session has no durable Forge log, so a report could never reach Forge",
                status=503,
            )
        turn_id = f"{REPORT_TURN_PREFIX}{uuid.uuid4().hex}"
        turn = ConversationTurn(
            **build_report_turn(report, turn_id=turn_id, created_at=datetime.now(UTC).isoformat())
        )
        entry = broker._append_turn(turn)
        if entry is None:
            raise ForgeApiError("the durable log refused the report turn", status=503)
        receipt = broker._watch_event_log_entry(entry)
        await broker._channels.broadcast({"type": "conversation.turn", "turn": turn_record(turn)})
        stored = await broker._await_event_log_receipt(
            receipt, broker._settings.forge_mcp.notify_confirm_timeout_s
        )
        if stored is False:
            raise ForgeApiError(
                "the report's log entry was not stored (dropped while Forge was unreachable, "
                "or its sequence conflicted)",
                status=409,
            )
        return {
            "turn_id": turn_id,
            "session_seq": entry["seq"],
            "url": report.url,
            "state": STATE_COMMITTED if stored else STATE_PENDING,
        }


def _text_only(
    draft: NotificationDraft, detail: str
) -> tuple[NotificationDraft, list[dict[str, Any]], str]:
    """The draft, receipts and warning of a send whose files the full store refused."""
    return (
        draft.text_only_storage_full(),
        [],
        f"{STORAGE_FULL_CODE}: the attachments were not stored ({detail}). "
        f'The notification was sent without them, marked "{STORAGE_FULL_NOTE}"; '
        "do not send it again",
    )
