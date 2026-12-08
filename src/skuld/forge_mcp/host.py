"""The broker as the Forge MCP host: its own session's environment and notifications."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from niuu.build_identity import build_identity
from niuu.domain.artifact_reports import ArtifactReport, build_report_turn
from niuu.domain.notifications import (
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


class BrokerForgeMcpHost(ForgeMcpHost):
    """Environment and notify for the broker's own session."""

    def __init__(self, broker: Broker, client: ForgeClient) -> None:
        self._broker = broker
        self._client = client
        # Keyed notifies run one at a time, so two concurrent retries of one key
        # cannot both miss the recorded turn and record it twice.
        self._keyed_notify_lock = asyncio.Lock()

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
        async with self._keyed_notify_lock:
            recorded = self._recorded_notification(turn_id)
            if recorded is not None:
                return recorded
            return await self._record(draft, turn_id)

    def _recorded_notification(self, turn_id: str) -> dict[str, Any] | None:
        """What an earlier keyed notify recorded under ``turn_id``, from the history."""
        for turn in reversed(self._broker._conversation_turns):
            if turn.id != turn_id or not turn.parts:
                continue
            notification = turn.parts[0].get("input") or {}
            return {
                "notification_id": notification.get("notification_id"),
                "turn_id": turn_id,
                "state": STATE_DUPLICATE,
                "attachments": [
                    {"index": index, "file_id": ref.get("file_id"), "role": ref.get("role")}
                    for index, ref in enumerate(notification.get("attachments") or [])
                ],
            }
        return None

    async def _record(self, draft: NotificationDraft, turn_id: str) -> dict[str, Any]:
        broker = self._broker
        draft, receipts, warning = await self._stage_attachments(draft)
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
        entry = broker._append_turn(turn)
        if entry is None:
            raise ForgeApiError("the durable log refused the notification turn", status=503)
        receipt = broker._watch_event_log_entry(entry)
        await broker._channels.broadcast({"type": "conversation.turn", "turn": turn_record(turn)})
        stored = await broker._await_event_log_receipt(
            receipt, broker._settings.forge_mcp.notify_confirm_timeout_s
        )
        if stored is False:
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
            raise ForgeApiError(f"storage_full: {exc}", status=507, code="storage_full") from exc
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
