"""Legacy notification images as attachments (LEX-3065, rich notifications S9; §11).

Before attachments (S1), a notification's ``image`` was copied into
``forge_notification_images`` (bytes in Postgres). S1 maps a new ``image: {file_id}``
to ``attachments[0]`` at send time, but older image notifications, and every
``image: {url}`` send (whose bytes the image worker copies later), have no
attachment. This job gives each of them one, so they read and open the same way
in the feed:

* a ``ready`` image's stored original is kept in the durable presented-file store
  (reusing the session's own presented copy when it holds the same bytes), pinned
  like any attachment, and recorded as ``attachments[0]`` (role ``primary``, kind
  from the bytes). Its thumbnail is queued for the attachment renderer (S6); the
  send-time path is unchanged.
* a ``failed`` image (its bytes were never stored) becomes a ``missing`` attachment
  carrying the image's error, which the feed already shows.

Why a job and not a migration: the bytes must land in the presented-file store on
disk, which SQL cannot write. The job is idempotent (a notification that has an
attachment is never touched again, and the insert skips an existing index), so it
runs at start and every ``interval_seconds``, which also picks up url images
settled since. ``forge_notification_images`` is only read, never changed.

A full store skips the row (logged at error, counted, tried again next pass): a
legacy image is never recorded "missing" because of space, and nothing is evicted.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID

from niuu.domain.notifications import AttachmentKind, AttachmentRole, NotificationAttachmentRef
from volundr.domain.notification_ports import (
    LegacyImageBackfillRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import (
    LegacyNotificationImage,
    NotificationAttachment,
    NotificationAttachmentState,
    NotificationImageState,
    NotificationThumbState,
    initial_thumb_state,
)
from volundr.domain.presented_files import PresentedFileQuotaError, is_presented_file_id
from volundr.domain.services.notification_attachments import (
    NotificationAttachmentResolver,
    attachment_url_name,
)

logger = logging.getLogger(__name__)

#: Where a legacy image of a notification without a session is kept in the store.
NO_SESSION = UUID(int=0)

_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


@dataclass
class ImageBackfillStats:
    passes: int = 0
    mapped: int = 0
    missing: int = 0
    storage_full: int = 0
    failures: int = 0
    pass_failures: int = 0
    last_pass_at: str | None = None


def backfill_file_id(notification_id: UUID) -> str:
    """The presented-file id a legacy image is kept under: one per notification, so a
    second pass finds the same copy."""
    return f"pf_{notification_id.hex}"


class NotificationImageBackfill:
    """Maps legacy notification images to attachments, at start and on an interval."""

    def __init__(
        self,
        images: LegacyImageBackfillRepository,
        resolver: NotificationAttachmentResolver,
        *,
        thumbnail_scheduler: NotificationThumbnailScheduler | None,
        batch_size: int,
        interval_seconds: float,
    ) -> None:
        if batch_size < 1:
            raise ValueError("notifications.attachments.image_backfill.batch_size must be >= 1")
        if interval_seconds <= 0:
            raise ValueError(
                "notifications.attachments.image_backfill.interval_seconds must be positive"
            )
        self._images = images
        self._resolver = resolver
        self._thumbnails = thumbnail_scheduler
        self._batch_size = batch_size
        self._interval = interval_seconds
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self.stats = ImageBackfillStats()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="notification-image-backfill")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stopping.set()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
                return
            except TimeoutError:
                pass

    async def run_once(self) -> int | None:
        """One pass; the attachments recorded, or ``None`` when the pass failed
        (logged at error and counted; the next pass tries again)."""
        try:
            return await self.run_pass()
        except Exception:
            self.stats.pass_failures += 1
            logger.error(
                "legacy notification image backfill pass failed; the next pass, in %g s "
                "(notifications.attachments.image_backfill.interval_seconds), tries again",
                self._interval,
                exc_info=True,
            )
            return None

    async def run_pass(self) -> int:
        """Map every settled legacy image that has no attachment yet; returns how many
        attachments were recorded."""
        async with self._lock:
            recorded = 0
            pending_thumbs = False
            after: tuple[datetime, UUID] | None = None
            while True:
                rows = await self._images.list_unmapped(after=after, limit=self._batch_size)
                for row in rows:
                    attachment = await self._map(row)
                    if attachment is None:
                        continue
                    recorded += 1
                    pending_thumbs |= attachment.thumb_state is NotificationThumbState.PENDING
                if len(rows) < self._batch_size:
                    break
                after = (rows[-1].created_at, rows[-1].notification_id)
            self.stats.passes += 1
            self.stats.last_pass_at = datetime.now(UTC).isoformat()
            if pending_thumbs and self._thumbnails is not None:
                self._thumbnails.wake()
            if recorded:
                logger.info("mapped %d legacy notification image(s) to attachments", recorded)
            return recorded

    async def _map(self, row: LegacyNotificationImage) -> NotificationAttachment | None:
        holds: list[str] = []
        try:
            attachment = await self._attachment(row, holds)
            if attachment is None:
                return None
            if self._thumbnails is not None:
                attachment = attachment.model_copy(
                    update={"thumb_state": initial_thumb_state(attachment.kind, attachment.state)}
                )
            if not await self._images.insert_attachment(row.notification_id, attachment):
                return None
        except PresentedFileQuotaError as exc:
            self.stats.storage_full += 1
            logger.error(
                "legacy image of notification %s not mapped, storage full: %s. It is tried "
                "again next pass; its `image` is shown as before",
                row.notification_id,
                exc,
            )
            return None
        except OSError as exc:
            self.stats.failures += 1
            logger.error(
                "legacy image of notification %s not mapped: %s (tried again next pass)",
                row.notification_id,
                exc,
            )
            return None
        finally:
            if holds:
                self._resolver.unhold(holds)
        if attachment.state is NotificationAttachmentState.MISSING:
            self.stats.missing += 1
        else:
            self.stats.mapped += 1
        return attachment

    async def _attachment(
        self, row: LegacyNotificationImage, holds: list[str]
    ) -> NotificationAttachment | None:
        if row.state is not NotificationImageState.READY or row.content is None:
            return self._missing(row)
        session_id = row.session_id or NO_SESSION
        digest = hashlib.sha256(row.content).hexdigest()
        file_id = backfill_file_id(row.notification_id)
        if (
            row.source_kind == "file_id"
            and row.session_id is not None
            and is_presented_file_id(row.source_ref)
            and await self._resolver.stored_sha256(session_id, row.source_ref) == digest
        ):
            # The session's own presented copy holds these bytes: attach that one.
            file_id = row.source_ref
        ref = NotificationAttachmentRef(file_id=file_id, role=AttachmentRole.PRIMARY, alt=row.alt)
        return await self._resolver.adopt(
            session_id,
            file_id,
            ref,
            index=0,
            name=self._name(row),
            mime=row.mime or "application/octet-stream",
            data=row.content,
            holds=holds,
        )

    @staticmethod
    def _name(row: LegacyNotificationImage) -> str:
        if row.source_kind == "url":
            return attachment_url_name(row.source_ref)
        return "image" + _EXTENSIONS.get(row.mime or "", "")

    def _missing(self, row: LegacyNotificationImage) -> NotificationAttachment:
        reason = row.error or "the image was never stored"
        return NotificationAttachment(
            index=0,
            role=AttachmentRole.PRIMARY,
            file_id=row.source_ref if row.source_kind == "file_id" else "",
            kind=AttachmentKind.IMAGE,
            name=self._name(row),
            mime=row.mime or "application/octet-stream",
            size=0,
            sha256="",
            alt=row.alt,
            source_session_id=row.session_id,
            state=NotificationAttachmentState.MISSING,
            error=f"the legacy image was not stored: {reason}",
        )

    def health(self) -> dict[str, object]:
        return {"enabled": True, **asdict(self.stats)}
