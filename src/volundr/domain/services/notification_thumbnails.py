"""Rendering attachment thumbnails: the background worker behind ``thumb_state``
(LEX-3062, rich notifications S6; design §4).

When the projection records a notification whose attachments have a thumbnail kind
(image, PDF, HTML, Markdown), each such attachment is recorded ``thumb_state =
pending`` in the same transaction and this worker is woken. It claims pending
renders (lease + attempt fence, like the image copies), reads the attachment's
pinned bytes from the presented-file store, renders through
:class:`AttachmentThumbnailRenderer` (out of process, under a hard deadline, with
bounded concurrency) and settles the attachment ``ready``, ``failed`` or ``none``.

The notification is committed and announced before any of this runs, so a
thumbnail can never delay or fail its notification. When a thumbnail is ready the
notification is announced again (``session_notification``, same id), so live
clients pick up ``thumb_url`` in place, as they do for a superseded item.

Failure is explicit: a refused, crashed or timed-out render settles ``failed`` with
the reason; a thumbnail that cannot fit ``max_bytes`` settles ``none`` and is
logged at error (a cap hit). Every outcome is counted on ``/health``. A defect (an
unexpected exception) leaves the claim in place; it is logged, counted and retried
after its lease.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from niuu.domain.guild_membership import GuildInstance
from volundr.domain.notification_ports import (
    AttachmentThumbnailRenderer,
    NotificationRepository,
    NotificationThumbnailRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import (
    PendingAttachmentThumb,
    ThumbnailOutcome,
    ThumbnailRenderError,
)
from volundr.domain.ports import EventBroadcaster
from volundr.domain.services.notification_images import notification_event

logger = logging.getLogger(__name__)

#: Where an attachment's pinned bytes are, by sha256 (``None`` when they are gone).
PinnedPath = Callable[[str], Awaitable[Path | None]]


@dataclass(frozen=True)
class ThumbnailWorkerSettings:
    poll_interval_seconds: float
    batch_size: int
    lease_seconds: float
    render_timeout_seconds: float
    max_concurrent_renders: int

    def __post_init__(self) -> None:
        if self.render_timeout_seconds >= self.lease_seconds:
            raise ValueError("render_timeout_seconds must be shorter than lease_seconds")
        if self.batch_size < 1 or self.max_concurrent_renders < 1:
            raise ValueError("batch_size and max_concurrent_renders must be at least 1")


@dataclass
class ThumbnailWorkerStats:
    """Counters for ``/health`` (``notification_thumbnails``)."""

    claimed: int = 0
    rendered: int = 0
    failed: int = 0
    timed_out: int = 0
    none: int = 0
    too_large: int = 0
    unavailable: int = 0
    missing_bytes: int = 0
    loop_errors: int = 0


class NotificationThumbnailWorker(NotificationThumbnailScheduler):
    """Renders pending attachment thumbnails and re-announces each notification that
    gains one."""

    def __init__(
        self,
        thumbnails: NotificationThumbnailRepository,
        notifications: NotificationRepository,
        renderer: AttachmentThumbnailRenderer,
        pinned_path: PinnedPath,
        settings: ThumbnailWorkerSettings,
        *,
        broadcaster: EventBroadcaster | None,
        guild_instance: GuildInstance | None = None,
    ) -> None:
        self._thumbnails = thumbnails
        self._notifications = notifications
        self._renderer = renderer
        self._pinned_path = pinned_path
        self._settings = settings
        self._broadcaster = broadcaster
        self._instance_fields = guild_instance.fields() if guild_instance else {}
        self._stopping = asyncio.Event()
        self._woken = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.stats = ThumbnailWorkerStats()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def health(self) -> dict[str, object]:
        """The counters plus what the renderer can render with."""
        return {**self.stats.__dict__, "renderer": self._renderer.describe()}

    def wake(self) -> None:
        self._woken.set()

    async def start(self) -> None:
        if self.running:
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="notification-thumbnail-worker")
        logger.info(
            "Notification thumbnail worker started (batch=%d, concurrency=%d, timeout=%gs)",
            self._settings.batch_size,
            self._settings.max_concurrent_renders,
            self._settings.render_timeout_seconds,
        )

    async def stop(self) -> None:
        """Stop polling; in-flight renders get ``render_timeout_seconds`` to finish.

        A render still in flight after that is cancelled (its process killed) and its
        attachment re-claimed after the lease expires.
        """
        task = self._task
        if task is None:
            return
        self._stopping.set()
        self._woken.set()
        done, _ = await asyncio.wait({task}, timeout=self._settings.render_timeout_seconds)
        if not done:
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._task = None
        logger.info(
            "Notification thumbnail worker stopped: rendered=%d failed=%d timed_out=%d none=%d",
            self.stats.rendered,
            self.stats.failed,
            self.stats.timed_out,
            self.stats.none,
        )

    async def _loop(self) -> None:
        try:
            await self._renderer.warm_up()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.stats.loop_errors += 1
            logger.exception("Thumbnail renderer warm-up failed unexpectedly")
        while not self._stopping.is_set():
            self._woken.clear()
            try:
                claimed = await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.stats.loop_errors += 1
                logger.exception("Notification thumbnail poll failed")
                claimed = 0
            if claimed >= self._settings.batch_size:
                continue  # A full batch: more renders are probably pending right now.
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._woken.wait(), timeout=self._settings.poll_interval_seconds
                )

    async def run_once(self) -> int:
        """Claim one batch of pending renders and settle it; returns how many were claimed."""
        batch = await self._thumbnails.claim_pending(
            limit=self._settings.batch_size, lease_seconds=self._settings.lease_seconds
        )
        if not batch:
            return 0
        self.stats.claimed += len(batch)
        slots = asyncio.Semaphore(self._settings.max_concurrent_renders)
        ready = await asyncio.gather(*(self._process(pending, slots) for pending in batch))
        # One announcement per notification that gained a thumbnail in this batch.
        for notification_id in dict.fromkeys(
            pending.notification_id for pending, done in zip(batch, ready, strict=True) if done
        ):
            await self._announce(notification_id)
        return len(batch)

    async def _process(self, pending: PendingAttachmentThumb, slots: asyncio.Semaphore) -> bool:
        """Render and settle one claim; returns whether it settled ``ready``."""
        try:
            async with slots:
                return await self._render(pending)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A defect in one render must not stall the batch; the claim stays and is
            # retried after its lease.
            self.stats.loop_errors += 1
            logger.exception(
                "Thumbnail of attachment %d of notification %s failed unexpectedly; "
                "retried after its lease",
                pending.index,
                pending.notification_id,
            )
            return False

    async def _render(self, pending: PendingAttachmentThumb) -> bool:
        source = await self._pinned_path(pending.sha256)
        if source is None:
            self.stats.missing_bytes += 1
            logger.error(
                "Attachment %d of notification %s (sha256 %s) has no bytes in the "
                "presented-file store; no thumbnail",
                pending.index,
                pending.notification_id,
                pending.sha256,
            )
            await self._settle(
                pending,
                ThumbnailRenderError(
                    "the attachment's bytes are no longer on this Forge",
                    outcome=ThumbnailOutcome.FAILED,
                    reason_code="missing_bytes",
                ),
            )
            return False
        try:
            thumb = await self._renderer.render(pending.kind, source)
        except ThumbnailRenderError as exc:
            await self._settle(pending, exc)
            return False
        settled = await self._thumbnails.mark_ready(pending, thumb)
        if settled:
            self.stats.rendered += 1
            logger.info(
                "Thumbnail of attachment %d of notification %s (%s): %s %dx%d, %d bytes",
                pending.index,
                pending.notification_id,
                pending.kind.value,
                thumb.mime,
                thumb.width,
                thumb.height,
                len(thumb.content),
            )
        return settled

    async def _settle(self, pending: PendingAttachmentThumb, exc: ThumbnailRenderError) -> None:
        settled = await self._thumbnails.mark_settled(pending, outcome=exc.outcome, error=str(exc))
        if not settled:
            return
        if exc.outcome is ThumbnailOutcome.NONE:
            self.stats.none += 1
        else:
            self.stats.failed += 1
        if exc.reason_code == "timed_out":
            self.stats.timed_out += 1
        elif exc.reason_code == "too_large":
            self.stats.too_large += 1
        elif exc.reason_code == "unavailable":
            self.stats.unavailable += 1
        # A cap hit (too_large) and every failure are loud; "no thumbnail for this
        # kind" is the expected steady state for that kind.
        level = logging.INFO if exc.reason_code == "unsupported" else logging.ERROR
        logger.log(
            level,
            "No thumbnail for attachment %d of notification %s (%s, %s): %s",
            pending.index,
            pending.notification_id,
            pending.kind.value,
            exc.reason_code,
            exc,
        )

    async def _announce(self, notification_id: UUID) -> None:
        """Announce the notification again now that it carries a thumbnail."""
        if self._broadcaster is None:
            return
        notification = await self._notifications.get(notification_id)
        if notification is None:
            return
        await self._broadcaster.publish(notification_event(notification, self._instance_fields))
