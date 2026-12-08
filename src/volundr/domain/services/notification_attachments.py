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
from dataclasses import dataclass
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
#: The status a full store answers with (as the presented-file upload does).
STORAGE_FULL_STATUS = 507

_ZIP_MAGIC = b"PK\x03\x04"
_MAX_NAME_CHARS = 255
_URL_FALLBACK_NAME = "attachment"


@dataclass
class AttachmentStats:
    """Counters for the health surface: every refusal and every missing file."""

    staged: int = 0
    refused: int = 0
    storage_full: int = 0
    missing: int = 0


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
    ) -> None:
        self._store = store
        self._quota = quota
        self._fetcher = url_fetcher
        self.stats = AttachmentStats()

    async def pinned_path(self, attachment: NotificationAttachment) -> Path | None:
        """Where the bytes of a recorded attachment are, or ``None`` when gone."""
        return await self._store.get_pinned(attachment.sha256)

    # -- send time (strict) ---------------------------------------------------

    async def stage(
        self, session_id: UUID, refs: list[NotificationAttachmentRef]
    ) -> list[NotificationAttachment]:
        """Check, copy and pin every attachment, or raise and keep nothing new."""
        refs = with_primary(refs)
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
        fetched: dict[int, _Fetched] = {}
        for index, ref in enumerate(refs):
            if ref.url is None:
                continue
            item = await self._fetch(index, ref)
            total += len(item.data)
            self._check_total(total)
            fetched[index] = item
        stored.update(await self._store_copies(session_id, fetched))
        attachments = []
        for index, ref in enumerate(refs):
            record = stored[index]
            await self._store.pin(session_id, record.file_id)
            attachments.append(await self._attachment(index, ref, record))
        self.stats.staged += len(attachments)
        return attachments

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
        self, session_id: UUID, fetched: dict[int, _Fetched]
    ) -> dict[int, PresentedFile]:
        """Store every URL copy, or none: the quota is checked for all of them at once."""
        if not fetched:
            return {}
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
                    )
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
        return await self._attachment(index, ref, record)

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
