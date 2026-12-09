"""Ports the Forge MCP tools call. Adapters live with each host (Skuld broker, Forge)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from niuu.domain.artifact_reports import ArtifactReport
from niuu.domain.notifications import NotificationDraft
from niuu.forge_mcp.models import ForgeApiError


class ForgeClient(ABC):
    """Forge REST (``/api/v1/forge``) as the tools need it.

    Implementations raise :class:`niuu.forge_mcp.models.ForgeApiError` for HTTP
    failures or an unreachable Forge; they never return an error body as data.
    ``instance_id`` names the owning Guild node when the caller knows it; a
    facade routes session-scoped calls to the owner either way.
    """

    @abstractmethod
    async def list_notifications(self, params: dict[str, str]) -> dict[str, Any]:
        """``GET /notifications`` with already-encoded query parameters."""

    @abstractmethod
    async def list_sessions(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """``GET /sessions``."""

    @abstractmethod
    async def get_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        """``GET /sessions/{id}``."""

    @abstractmethod
    async def get_conversation(
        self, session_id: str, *, turns: int, instance_id: str | None
    ) -> dict[str, Any]:
        """``GET /sessions/{id}/conversation`` windowed to the last ``turns`` turns."""

    @abstractmethod
    async def send_message(
        self, session_id: str, *, content: str, request_id: str, instance_id: str | None
    ) -> dict[str, Any]:
        """``POST /sessions/{id}/messages`` with a caller-stable ``request_id``."""

    @abstractmethod
    async def get_message_delivery(
        self, session_id: str, *, request_id: str, instance_id: str | None
    ) -> dict[str, Any]:
        """``GET /sessions/{id}/message-deliveries/{request_id}``."""

    @abstractmethod
    async def create_session(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /sessions`` (creates and starts)."""

    @abstractmethod
    async def start_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        """``POST /sessions/{id}/start``."""

    @abstractmethod
    async def stop_session(self, session_id: str, *, instance_id: str | None) -> dict[str, Any]:
        """``POST /sessions/{id}/stop``."""

    @abstractmethod
    async def submit_notification(
        self,
        session_id: str,
        draft: NotificationDraft,
        *,
        idempotency_key: str,
        instance_id: str | None,
    ) -> dict[str, Any]:
        """``POST /sessions/{id}/notifications``: a feed-only direct submit."""

    @abstractmethod
    async def stage_notification_attachments(
        self, session_id: str, attachments: list[dict[str, Any]], *, timeout_s: float
    ) -> dict[str, Any]:
        """``POST /sessions/{id}/notifications/attachments`` (LEX-3057): Forge checks,
        copies and pins them; returns ``{enabled, attachments: [...]}``."""

    @abstractmethod
    async def update_description(
        self, session_id: str, changes: dict[str, str | None]
    ) -> dict[str, Any]:
        """``PUT /sessions/{id}/description``: sent keys replace, ``None`` clears."""

    @abstractmethod
    async def set_display_name(
        self, session_id: str, display_name: str | None, *, instance_id: str | None
    ) -> dict[str, Any]:
        """``PUT /sessions/{id}/display-name`` (another session; ``None`` clears)."""

    @abstractmethod
    async def set_icon(self, session_id: str, data: bytes) -> dict[str, Any]:
        """``PUT /sessions/{id}/icon`` with the image bytes; returns ``{icon_etag, size}``."""

    @abstractmethod
    async def clear_icon(self, session_id: str) -> None:
        """``DELETE /sessions/{id}/icon``."""


class ForgeMcpHost(ABC):
    """The caller's own context: who is asking, and how its notifications are recorded."""

    @property
    @abstractmethod
    def session_id(self) -> str | None:
        """The calling session's Forge id, or ``None`` for an agent outside Forge."""

    @abstractmethod
    async def environment(self) -> dict[str, Any]:
        """Describe the caller's runtime. Must never include credentials."""

    @abstractmethod
    async def notify(
        self, draft: NotificationDraft, *, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Record a notification; return ``{notification_id, turn_id, session_seq, state}``.

        With ``idempotency_key``, a retry with the same key returns the notification
        already recorded for it instead of recording a second one.
        """

    async def notify_storage_full(
        self, draft: NotificationDraft, *, detail: str, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """Record ``draft`` text-only because its files were refused for a full store.

        Only a session's own broker stages files before ``notify`` (the shell shims), so
        only it can get here; other hosts refuse."""
        raise ForgeApiError(
            "a text-only storage-full send comes from the session's own shell commands "
            "(forge-notify --attach, present-file --notify); call notify instead",
            status=501,
        )

    async def read_icon_file(self, path: str) -> bytes:
        """Read an image file from the caller's own workspace or home.

        Only a session's own broker can see those files; other hosts refuse."""
        raise ForgeApiError(
            "set_session_icon with a path needs the session's own Forge MCP (it reads that "
            "session's files); call it from the session, or use `forge-icon <path>` there",
            status=501,
        )

    async def read_presented_file(self, file_id: str) -> bytes:
        """Read a file the caller's own session staged with present-file.

        Only a session's own broker holds those copies; other hosts refuse."""
        raise ForgeApiError(
            "set_session_icon with a file_id needs the session's own Forge MCP (it reads "
            "that session's presented files); call it from the session",
            status=501,
        )

    async def report_artifact(self, report: ArtifactReport) -> dict[str, Any]:
        """Record an explicit artifact report in the caller's durable log.

        Only a session's own broker can; other hosts refuse."""
        raise ForgeApiError(
            "report_artifact needs a Forge session's own MCP (it writes that session's log)",
            status=501,
        )
