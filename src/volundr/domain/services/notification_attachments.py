"""Notification attachments: resolving, copying and pinning the documents (LEX-3057).

A notification may carry up to :data:`MAX_ATTACHMENTS` documents, each a file the
sending session presented (``file_id``) or an https URL. Forge keeps the bytes in
its durable presented-file store, the same store ``present-file`` writes to, and
pins each attached file by its sha256 so deleting the session never deletes it
(D2: attachments are kept forever).

Two ways in:

* :meth:`NotificationAttachmentResolver.stage` runs at send time (the submit API and
  the broker's ``notify``). It is strict: an unknown file, a file over
  :data:`MAX_ATTACHMENT_BYTES`, a notification over
  :data:`MAX_NOTIFICATION_ATTACHMENT_BYTES`, a refused URL or a full store raises
  :class:`NotificationAttachmentError` and nothing is kept. URL bytes are fetched
  once and stored as a new presented file of the session, so the turn and the
  notification name only ``file_id``s.
* :meth:`NotificationAttachmentResolver.resolve_recorded` runs when Forge records a
  notification (the projection of a session's log, the legacy ``image``/``links``
  mapping). A file that is not there is recorded ``missing`` with the reason and
  logged at error level, never dropped: the log is the source of truth and one bad
  reference must not block the batch.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID

from niuu.domain.attachment_sniff import SNIFF_HEAD_BYTES, sniff_attachment
from niuu.domain.notifications import (
    MAX_ATTACHMENT_BYTES,
    MAX_NOTIFICATION_ATTACHMENT_BYTES,
    AttachmentKind,
    AttachmentRole,
    NotificationAttachmentRef,
    NotificationDraft,
    NotificationLinkKind,
    with_primary,
)
from volundr.domain.notification_ports import NotificationAttachmentUrlFetcher
from volundr.domain.notifications import (
    NotificationAttachment,
    NotificationAttachmentError,
    NotificationAttachmentState,
    NotificationImageError,
    NotificationImageTooLargeError,
)
from volundr.domain.presented_files import (
    ORIGIN_NOTIFICATION_URL,
    PresentedFile,
    PresentedFileQuota,
    PresentedFileQuotaError,
    PresentedFileStore,
    is_presented_file_id,
)

logger = logging.getLogger(__name__)

#: ``code`` values a refused attachment carries (the HTTP ``detail.code``).
CODE_NOT_FOUND = "attachment_not_found"
CODE_TOO_LARGE = "attachment_too_large"
CODE_TOTAL_TOO_LARGE = "attachments_too_large"
CODE_URL_REFUSED = "attachment_url_refused"
CODE_STORAGE_FULL = "storage_full"
CODE_UNAVAILABLE = "attachments_unavailable"
CODE_RATE_LIMITED = "attachment_rate_limited"
#: The status a full store answers with (as the presented-file upload does).
STORAGE_FULL_STATUS = 507
#: The window ``session_staging_bytes_per_hour`` counts over.
_BUDGET_WINDOW_SECONDS = 3600.0

_ZIP_MAGIC = b"PK\x03\x04"
_MAX_NAME_CHARS = 255
_URL_FALLBACK_NAME = "attachment"


@dataclass
class AttachmentStats:
    """Counters for the health surface: every refusal, missing file and sweep."""

    staged: int = 0
    refused: int = 0
    storage_full: int = 0
    rate_limited: int = 0
    missing: int = 0
    released_pins: int = 0
    released_copies: int = 0
    swept_pins: int = 0
    swept_copies: int = 0
    sweep_failures: int = 0


@dataclass
class StagedAttachments:
    """What one :meth:`NotificationAttachmentResolver.stage` call made.

    ``new_pins`` and ``new_copies`` are what this staging added to the store, so a
    send that fails after staging can take them back (``release``).
    """

    session_id: UUID
    attachments: list[NotificationAttachment]
    new_pins: list[str] = field(default_factory=list)
    new_copies: list[str] = field(default_factory=list)
    digests: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SweepResult:
    unpinned: list[str]
    deleted_copies: list[str]


#: Which of these digests a recorded notification names (the repository's answer).
ReferencedDigests = Callable[[list[str]], Awaitable[set[str]]]


@dataclass(frozen=True)
class _Fetched:
    ref: NotificationAttachmentRef
    data: bytes
    name: str


def legacy_attachment_refs(draft: NotificationDraft) -> list[NotificationAttachmentRef]:
    """The attachments an old-shape draft stands for (design §2 legacy mapping).

    ``image: {file_id}`` is the primary attachment and every ``links[kind=file]`` with
    a present-file id a supporting one; a draft that sends ``attachments`` itself is
    not mapped. Old readers keep reading ``image`` and ``links`` unchanged.
    """
    if draft.attachments is not None:
        return []
    refs: list[NotificationAttachmentRef] = []
    if draft.image is not None and draft.image.file_id is not None:
        refs.append(
            NotificationAttachmentRef(
                file_id=draft.image.file_id, role=AttachmentRole.PRIMARY, alt=draft.image.alt
            )
        )
    for link in draft.links:
        if link.kind is not NotificationLinkKind.FILE or not is_presented_file_id(
            link.file_id or ""
        ):
            continue
        refs.append(
            NotificationAttachmentRef(
                file_id=link.file_id, role=AttachmentRole.SUPPORTING, label=link.label
            )
        )
    return with_primary(refs) if refs else []


class NotificationAttachmentResolver:
    """Resolves attachment references against the durable presented-file store."""

    def __init__(
        self,
        store: PresentedFileStore,
        quota: PresentedFileQuota,
        url_fetcher: NotificationAttachmentUrlFetcher,
        *,
        referenced: ReferencedDigests,
        session_staging_bytes_per_hour: int,
        unreferenced_grace_seconds: float,
        fetch_deadline_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._referenced = referenced
        self._quota = quota
        self._fetcher = url_fetcher
        self._budget = session_staging_bytes_per_hour
        self._fetch_deadline = fetch_deadline_seconds
        self._grace = timedelta(seconds=unreferenced_grace_seconds)
        self._clock = clock
        self._spent: dict[UUID, deque[tuple[float, int]]] = {}
        # Digests a send in this process staged and has not recorded yet: never
        # released or swept from under it.
        self._held: Counter[str] = Counter()
        self.stats = AttachmentStats()

    async def pinned_path(self, attachment: NotificationAttachment) -> Path | None:
        """Where the bytes of a recorded attachment are, or ``None`` when gone."""
        return await self._store.get_pinned(attachment.sha256)

    # -- send time (strict) ---------------------------------------------------

    async def stage(
        self, session_id: UUID, refs: list[NotificationAttachmentRef]
    ) -> StagedAttachments:
        """Check, copy and pin every attachment, or raise and keep nothing new.

        The digests stay held (safe from :meth:`release` of another send and from
        :meth:`sweep`) until :meth:`settle` or :meth:`release`.
        """
        refs = with_primary(refs)
        batch = StagedAttachments(session_id=session_id, attachments=[])
        try:
            await self._stage(batch, refs)
        except BaseException:
            await self.release(batch)
            raise
        self._spend(session_id, sum(a.size for a in batch.attachments))
        self.stats.staged += len(batch.attachments)
        return batch

    async def _stage(self, batch: StagedAttachments, refs: list[NotificationAttachmentRef]) -> None:
        session_id = batch.session_id
        stored: dict[int, PresentedFile] = {}
        total = 0
        for index, ref in enumerate(refs):
            if ref.file_id is None:
                continue
            found = await self._store.get(session_id, ref.file_id)
            if found is None:
                self._refuse()
                raise NotificationAttachmentError(
                    f"attachments[{index}]: no presented file {ref.file_id} in this session. "
                    "Present the file with present-file first (and wait for it to finish), "
                    "then attach the file_id it returned",
                    status=404,
                    code=CODE_NOT_FOUND,
                )
            record = found[0]
            self._check_file_size(index, record.size, record.name)
            total += record.size
            stored[index] = record
        self._check_total(total)
        self._check_budget(session_id, total)
        fetched: dict[int, _Fetched] = {}
        try:
            async with asyncio.timeout(self._fetch_deadline):
                for index, ref in enumerate(refs):
                    if ref.url is None:
                        continue
                    item = await self._fetch(index, ref)
                    total += len(item.data)
                    self._check_total(total)
                    fetched[index] = item
        except TimeoutError as exc:
            self._refuse()
            raise NotificationAttachmentError(
                f"the url attachments did not arrive within {self._fetch_deadline:g} s "
                "(notifications.attachments.fetch_timeout_seconds); nothing was kept. "
                "Attach smaller or faster files, or present them first",
                status=422,
                code=CODE_URL_REFUSED,
            ) from exc
        self._check_budget(session_id, total)
        stored.update(await self._store_copies(batch, fetched))
        for index, ref in enumerate(refs):
            record = stored[index]
            self._hold(batch, record.sha256)
            if await self._store.get_pinned(record.sha256) is None:
                batch.new_pins.append(record.sha256)
            await self._store.pin(session_id, record.file_id)
            batch.attachments.append(await self._attachment(index, ref, record))

    # -- holds, release, budget, sweep -----------------------------------------

    def _hold(self, batch: StagedAttachments, digest: str) -> None:
        self._held[digest] += 1
        batch.digests.append(digest)

    def settle(self, batch: StagedAttachments) -> None:
        """The send that staged ``batch`` is recorded (or handed on): drop its holds."""
        for digest in batch.digests:
            self._held[digest] -= 1
            if self._held[digest] <= 0:
                del self._held[digest]
        batch.digests.clear()

    async def release(self, batch: StagedAttachments) -> None:
        """Take back what a send that failed after staging added (nothing
        half-written): its url copies, and its new pins that no notification
        references and no other send in flight holds. When the references cannot be
        read (the database is down), the pins are left for :meth:`sweep`."""
        self.settle(batch)
        for file_id in batch.new_copies:
            if await self._store.delete(batch.session_id, file_id):
                self.stats.released_copies += 1
        candidates = [d for d in dict.fromkeys(batch.new_pins) if d not in self._held]
        if not candidates:
            return
        try:
            kept = await self._referenced(candidates)
        except Exception:
            logger.error(
                "could not check the pins of a failed send; the sweep frees them after "
                "notifications.attachments.unreferenced_grace_seconds: %s",
                candidates,
                exc_info=True,
            )
            return
        for digest in candidates:
            if digest in kept or digest in self._held:
                continue
            if await self._store.unpin(digest):
                self.stats.released_pins += 1

    def _check_budget(self, session_id: UUID, size: int) -> None:
        now = self._clock()
        spent = self._spent.setdefault(session_id, deque())
        while spent and spent[0][0] <= now - _BUDGET_WINDOW_SECONDS:
            spent.popleft()
        used = sum(amount for _, amount in spent)
        if used + size <= self._budget:
            return
        self._refuse()
        self.stats.rate_limited += 1
        logger.error(
            "notification attachments refused, session over its staging budget: session=%s "
            "size=%d used=%d limit=%d (notifications.attachments.session_staging_bytes_per_hour)",
            session_id,
            size,
            used,
            self._budget,
        )
        raise NotificationAttachmentError(
            f"this session staged {used} bytes of attachments in the last hour; {size} more "
            f"would pass its limit of {self._budget} bytes "
            "(notifications.attachments.session_staging_bytes_per_hour). Wait, or attach "
            "smaller files",
            status=429,
            code=CODE_RATE_LIMITED,
        )

    def _spend(self, session_id: UUID, size: int) -> None:
        self._spent.setdefault(session_id, deque()).append((self._clock(), size))

    async def sweep(self, *, now: datetime | None = None) -> SweepResult:
        """Free staged pins and url copies no notification references.

        Only what is older than ``notifications.attachments.unreferenced_grace_seconds``
        and held by no send in flight: the send that staged it failed or never came.
        Referenced bytes are never freed (D2).
        """
        cutoff = (now or datetime.now(UTC)) - self._grace
        pins = await self._store.pinned_before(cutoff)
        copies = await self._store.files_with_origin(ORIGIN_NOTIFICATION_URL, cutoff)
        digests = sorted({*pins, *(copy.sha256 for copy in copies)})
        kept = await self._referenced(digests) if digests else set()
        unpinned: list[str] = []
        for digest in pins:
            if digest in kept or digest in self._held:
                continue
            if await self._store.unpin(digest):
                unpinned.append(digest)
        deleted: list[str] = []
        for copy in copies:
            if copy.sha256 in kept or copy.sha256 in self._held:
                continue
            if await self._store.delete(copy.session_id, copy.file_id):
                deleted.append(copy.file_id)
        self.stats.swept_pins += len(unpinned)
        self.stats.swept_copies += len(deleted)
        if unpinned or deleted:
            logger.info(
                "notification attachments sweep freed %d unreferenced pin(s) and %d url "
                "copy(ies) staged before %s",
                len(unpinned),
                len(deleted),
                cutoff.isoformat(),
            )
        return SweepResult(unpinned=unpinned, deleted_copies=deleted)

    def _check_file_size(self, index: int, size: int, name: str) -> None:
        if size <= MAX_ATTACHMENT_BYTES:
            return
        self._refuse()
        raise NotificationAttachmentError(
            f"attachments[{index}] ({name}) is {size} bytes; one attachment may be at most "
            f"{MAX_ATTACHMENT_BYTES} bytes (50 MiB). Shrink it (export a smaller PDF) or "
            "split it",
            status=413,
            code=CODE_TOO_LARGE,
        )

    def _check_total(self, total: int) -> None:
        if total <= MAX_NOTIFICATION_ATTACHMENT_BYTES:
            return
        self._refuse()
        raise NotificationAttachmentError(
            f"the attachments add up to more than {MAX_NOTIFICATION_ATTACHMENT_BYTES} bytes "
            "(100 MiB per notification). Send fewer or smaller files, or split them over "
            "several notifications",
            status=413,
            code=CODE_TOTAL_TOO_LARGE,
        )

    async def _fetch(self, index: int, ref: NotificationAttachmentRef) -> _Fetched:
        url = str(ref.url)
        try:
            fetched = await self._fetcher.fetch_document(url, max_bytes=MAX_ATTACHMENT_BYTES)
        except NotificationImageTooLargeError as exc:
            self._refuse()
            raise NotificationAttachmentError(
                f"attachments[{index}]: {exc}; one attachment may be at most "
                f"{MAX_ATTACHMENT_BYTES} bytes (50 MiB)",
                status=413,
                code=CODE_TOO_LARGE,
            ) from exc
        except NotificationImageError as exc:
            self._refuse()
            raise NotificationAttachmentError(
                f"attachments[{index}]: Forge could not copy {url}: {exc}",
                status=422,
                code=CODE_URL_REFUSED,
            ) from exc
        return _Fetched(ref=ref, data=fetched.content, name=_url_name(url))

    async def _store_copies(
        self, batch: StagedAttachments, fetched: dict[int, _Fetched]
    ) -> dict[int, PresentedFile]:
        """Store every URL copy, or none: the quota is checked for all of them at once.

        Each copy is listed in ``batch.new_copies`` as soon as it is written, so a
        failure part way is released whole.
        """
        if not fetched:
            return {}
        session_id = batch.session_id
        size = sum(len(item.data) for item in fetched.values())
        stored: dict[int, PresentedFile] = {}
        try:
            async with self._quota.lock:
                used = await self._store.total_bytes()
                if used + size > self._quota.max_total_bytes:
                    self._quota.refusals += 1
                    raise PresentedFileQuotaError(
                        size=size, used=used, limit=self._quota.max_total_bytes
                    )
                for index, item in fetched.items():
                    stored[index] = await self._store.put(
                        session_id,
                        f"pf_{secrets.token_hex(16)}",
                        name=item.name,
                        mime=sniff_attachment(item.data, item.name).mime,
                        data=item.data,
                        origin=ORIGIN_NOTIFICATION_URL,
                    )
                    batch.new_copies.append(stored[index].file_id)
        except PresentedFileQuotaError as exc:
            self._refuse()
            self.stats.storage_full += 1
            logger.error(
                "notification attachments refused, storage full: session=%s size=%d "
                "used=%d limit=%d",
                session_id,
                exc.size,
                exc.used,
                exc.limit,
            )
            raise NotificationAttachmentError(
                f"storage_full: the attachments were not stored. {exc}",
                status=STORAGE_FULL_STATUS,
                code=CODE_STORAGE_FULL,
            ) from exc
        return stored

    def _refuse(self) -> None:
        self.stats.refused += 1

    # -- record time (lenient, reported) ----------------------------------------

    async def resolve_recorded(
        self, session_id: UUID | None, refs: list[NotificationAttachmentRef]
    ) -> list[NotificationAttachment]:
        """Resolve and pin what a recorded notification names; missing files stay listed."""
        attachments: list[NotificationAttachment] = []
        for index, ref in enumerate(with_primary(refs)):
            attachments.append(await self._resolve_one(session_id, index, ref))
        return attachments

    async def _resolve_one(
        self, session_id: UUID | None, index: int, ref: NotificationAttachmentRef
    ) -> NotificationAttachment:
        if ref.file_id is None:
            return self._missing(
                index,
                ref,
                "url attachments are copied when the notification is sent; this one "
                "reached Forge without a copy",
            )
        if session_id is None:
            return self._missing(index, ref, "the notification has no session to read it from")
        try:
            record = await self._store.pin(session_id, ref.file_id)
        except LookupError:
            return self._missing(
                index,
                ref,
                f"Forge holds no durable copy of {ref.file_id} for this session (it was "
                "never stored, or the session was deleted first)",
            )
        except OSError as exc:
            return self._missing(index, ref, f"Forge could not pin {ref.file_id}: {exc}")
        try:
            return await self._attachment(index, ref, record)
        except (OSError, RuntimeError) as exc:
            return self._missing(index, ref, f"Forge could not read {ref.file_id}: {exc}")

    def _missing(
        self, index: int, ref: NotificationAttachmentRef, reason: str
    ) -> NotificationAttachment:
        self.stats.missing += 1
        logger.error("notification attachment %d (%s) is missing: %s", index, ref.wire(), reason)
        return NotificationAttachment(
            index=index,
            role=ref.role or AttachmentRole.SUPPORTING,
            file_id=ref.file_id or "",
            kind=AttachmentKind.OTHER,
            name=_url_name(ref.url) if ref.url else (ref.file_id or _URL_FALLBACK_NAME),
            mime="application/octet-stream",
            size=0,
            sha256="",
            label=ref.label,
            alt=ref.alt,
            state=NotificationAttachmentState.MISSING,
            error=reason,
        )

    # -- both -----------------------------------------------------------------

    async def _attachment(
        self, index: int, ref: NotificationAttachmentRef, record: PresentedFile
    ) -> NotificationAttachment:
        path = await self._store.get_pinned(record.sha256)
        if path is None:
            raise RuntimeError(f"pinned copy of {record.file_id} vanished right after pinning")
        sniffed = sniff_attachment(await asyncio.to_thread(_sniff_bytes, path), record.name)
        return NotificationAttachment(
            index=index,
            role=ref.role or AttachmentRole.SUPPORTING,
            file_id=record.file_id,
            kind=sniffed.kind,
            name=record.name,
            mime=sniffed.mime,
            size=record.size,
            sha256=record.sha256,
            label=ref.label,
            alt=ref.alt,
            source_session_id=record.session_id,
        )


def _sniff_bytes(path: Path) -> bytes:
    """The head of the file, or all of it for a zip (its directory is at the end)."""
    with path.open("rb") as handle:
        head = handle.read(SNIFF_HEAD_BYTES)
        if not head.startswith(_ZIP_MAGIC):
            return head
        return head + handle.read()


def _url_name(url: str) -> str:
    """A display name from a URL's last path segment."""
    segment = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    name = " ".join(segment.split()).replace("\\", "_")[:_MAX_NAME_CHARS]
    return name or _URL_FALLBACK_NAME


class NotificationAttachmentSweeper:
    """Runs :meth:`NotificationAttachmentResolver.sweep` every
    ``notifications.attachments.sweep_interval_seconds``.

    A failed pass is logged at error level and counted (``sweep_failures``); the next
    pass tries again, and nothing is freed by a pass that could not read the
    references.
    """

    def __init__(self, resolver: NotificationAttachmentResolver, *, interval_seconds: float):
        self._resolver = resolver
        self._interval = interval_seconds
        self._stopping = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="notification-attachment-sweep")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stopping.set()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._interval)
                return
            except TimeoutError:
                pass
            await self.run_once()

    async def run_once(self) -> SweepResult | None:
        try:
            return await self._resolver.sweep()
        except Exception:
            self._resolver.stats.sweep_failures += 1
            logger.error("notification attachments sweep failed", exc_info=True)
            return None
