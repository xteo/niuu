"""REST adapter for the durable session event log (full-fidelity transcript).

Three endpoints:
  * ``POST /sessions/{id}/log``       — append frames (producer: skuld), idempotent
  * ``GET  /sessions/{id}/log``       — cursor replay (consumers: web, iOS)
  * ``GET  /sessions/{id}/log/page``  — replay with raw cursor progress metadata

The log is the transcript source of truth. Producers append every frame with a
monotonic per-session ``seq``; consumers replay from ``?after=<seq>`` so a client
attaching at any time — including mid-turn or on a fresh device — reconstructs the
full conversation, with nothing dropped.

## Unified visibility contract (SRD FR-7 / INV-10)

The cold read applies the SAME internal-visibility gate as the live broadcast and
the paced replay: internal ``tool_use``/``tool_result`` blocks are filtered out by
the SHARED :func:`skuld.channels.filter_internal_blocks` predicate, with the SAME
default (``show_internal`` HIDDEN unless asked) and the SAME toggle semantics
(``?show_internal=true`` here == the ``set_internal_visibility`` wire-message on the
streaming paths). With internals hidden, the dropped frame set is identical across
live, replay, and this cold read for the same data. The raw-frame envelope (seq,
kind, role, request_id, payload, ts) is preserved verbatim for frames that pass the
gate; only the ``payload`` is filtered (and a frame whose payload is wholly internal
is dropped entirely, exactly as on the streaming paths).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from niuu.domain.services.token_scope import (
    FORGE_NOTIFY_SCOPE,
    FORGE_SESSION_READ_SCOPE,
    require_scope,
)
from niuu.domain.transcript_reducer import is_read_path_excluded
from skuld.channels import filter_internal_blocks
from volundr.adapters.inbound.forge_session_auth import require_bound_session
from volundr.domain.artifact_ports import ArtifactStoreUnavailableError
from volundr.domain.models import SessionLogEntry
from volundr.domain.notifications import NotificationStoreUnavailableError
from volundr.domain.ports import SessionEventLogRepository
from volundr.domain.services.session import SessionAccessDeniedError, SessionService
from volundr.domain.session_read_state import is_final_output
from volundr.domain.session_usage import observation

if TYPE_CHECKING:
    from volundr.domain.models import Session
    from volundr.domain.services.artifacts import ArtifactService
    from volundr.domain.services.notifications import NotificationService

logger = logging.getLogger(__name__)

MAX_LOG_BATCH = 1000
DEFAULT_REPLAY_LIMIT = 1000
MAX_REPLAY_LIMIT = 5000
MAX_KIND_LENGTH = 64

# INV-3c conflict sentinel. ``append`` is ON CONFLICT DO NOTHING, so a frame that
# re-uses a stored seq with a DISTINCT payload is silently swallowed. The ingest
# path detects that case (off the hot insert) and surfaces it LOUDLY: a warning,
# a ``conflicts`` response field, AND a queryable ``log_conflict`` sentinel frame
# appended at the tail — mirroring the ``log_gap`` overflow sentinel so any reader
# replaying the log can DETECT the collision instead of inferring nothing happened.
LOG_CONFLICT_KIND = "log_conflict"
LOG_CONFLICT_REASON = "distinct_payload_same_seq"

# Unified read-path visibility default (SRD FR-7 / INV-10): internal blocks are
# HIDDEN by default on every read path. Kept in lock-step with the live
# ``WebSocketChannel(show_internal=False)`` default and ``ReplayConfig`` — the
# composition root passes ``settings.replay.default_show_internal`` so all three
# read paths share ONE configured default.
DEFAULT_SHOW_INTERNAL = False


#: How many sessions ``/health`` names, and how much of each id: enough to find it.
HEALTH_CONFLICT_SESSIONS = 20
HEALTH_SESSION_ID_LENGTH = 8


class SequenceConflicts:
    """How many frames came with a number another frame had, per session, since start."""

    def __init__(self) -> None:
        self._sessions: Counter[UUID] = Counter()

    def add(self, session_id: UUID, count: int) -> None:
        self._sessions[session_id] += count

    def health(self) -> dict[str, Any]:
        """Numbers only: the total, and the sessions with the most."""
        return {
            "total": self._sessions.total(),
            "sessions": {
                str(session_id)[:HEALTH_SESSION_ID_LENGTH]: count
                for session_id, count in self._sessions.most_common(HEALTH_CONFLICT_SESSIONS)
            },
        }


def _gate_entries(entries: list[SessionLogEntry], *, show_internal: bool) -> list[SessionLogEntry]:
    """Apply the shared internal-visibility filter to a batch of raw frames.

    Reuses the exact ``filter_internal_blocks`` predicate the live broadcast and
    the paced replay use, threading the per-stream ``open_block_type`` so a
    ``content_block_delta``/``content_block_stop`` belonging to an internal block
    is dropped identically. A frame whose payload is wholly internal is dropped;
    a frame with mixed content keeps its non-internal blocks. The raw envelope is
    otherwise preserved verbatim.
    """
    if show_internal:
        return entries
    gated: list[SessionLogEntry] = []
    open_block_type: str | None = None
    for entry in entries:
        filtered, open_block_type = filter_internal_blocks(
            entry.payload, open_block_type=open_block_type
        )
        if filtered is None:
            continue
        gated.append(entry if filtered is entry.payload else replace(entry, payload=filtered))
    return gated


def _log_safe(session_id: UUID) -> str:
    return str(session_id).replace("\r", "").replace("\n", "")


async def _append_conflict_sentinel(
    log_repository: SessionEventLogRepository,
    *,
    session_id: UUID,
    conflicting_seqs: list[int],
    ts: datetime,
) -> None:
    """Append a queryable ``log_conflict`` sentinel at the tail (INV-3c).

    Mirrors the ``log_gap`` overflow sentinel: a detectable marker frame (NOT
    content — the shared reducer ignores ``log_conflict``) so a reader replaying
    the durable log can SEE that a distinct payload collided with an already-owned
    seq, instead of the collision vanishing into ON CONFLICT DO NOTHING.

    The sentinel rides at ``latest_seq + 1``, which is also the number the producer
    gives its next frame. That frame then clashes with the sentinel, and one more
    sentinel for it would take the number after: a chain that costs a frame of every
    later batch. So a clash with sentinels only adds none; the row that holds the
    number already marks the loss.
    """
    owners = await log_repository.read_seqs(session_id, conflicting_seqs)
    if owners and all(row.kind == LOG_CONFLICT_KIND for row in owners):
        return
    head = await log_repository.latest_seq(session_id)
    sentinel = SessionLogEntry(
        session_id=session_id,
        seq=head + 1,
        kind=LOG_CONFLICT_KIND,
        payload={
            "type": LOG_CONFLICT_KIND,
            "reason": LOG_CONFLICT_REASON,
            "conflicting_seqs": conflicting_seqs,
        },
        ts=ts,
        role=None,
        request_id=None,
    )
    await log_repository.append([sentinel])


class LogEntryIngest(BaseModel):
    """A single full-fidelity frame submitted by the producer."""

    seq: int = Field(..., ge=0, description="Monotonic per-session sequence number")
    kind: str = Field(
        ...,
        min_length=1,
        max_length=MAX_KIND_LENGTH,
        description="Wire frame type (assistant, content_block_delta, tool_use, ...)",
    )
    payload: dict = Field(default_factory=dict, description="Raw frame, preserved verbatim")
    role: str | None = Field(default=None, max_length=32)
    request_id: str | None = Field(default=None, description="Turn correlation id")
    ts: datetime | None = Field(default=None, description="Frame timestamp (defaults to now)")


class LogBatchRequest(BaseModel):
    """Batch of frames to append (producer retries are idempotent on seq)."""

    entries: list[LogEntryIngest] = Field(..., min_length=1, max_length=MAX_LOG_BATCH)
    renumbers: bool = Field(
        default=False,
        description=(
            "The producer moves frames to free seqs itself: when a seq belongs to another "
            "frame, store nothing of the batch and answer stored=false."
        ),
    )

    def can_renumber(self) -> bool:
        """Whether a stored row can be told from another frame's: each entry needs its
        own seq and the emission time the producer repeats on every try."""
        seqs = {entry.seq for entry in self.entries}
        return (
            self.renumbers
            and len(seqs) == len(self.entries)
            and all(entry.ts is not None and entry.ts.tzinfo for entry in self.entries)
        )


class LogAppendResponse(BaseModel):
    """Result of an append: how many submitted and the new cursor head."""

    submitted: int = Field(description="Number of entries submitted")
    latest_seq: int = Field(description="Highest seq now stored for the session")
    conflicts: list[int] = Field(
        default_factory=list,
        description=(
            "Seqs whose stored frame DIFFERS from the submitted payload (INV-3c). "
            "Non-empty means a distinct payload re-used an already-owned seq and was "
            "swallowed by ON CONFLICT DO NOTHING; a queryable 'log_conflict' sentinel "
            "frame is also appended at the tail so a replaying reader can detect it."
        ),
    )
    stored: bool | None = Field(
        default=None,
        description="False only for a producer that renumbers: nothing of the batch was stored",
    )
    taken: list[int] | None = Field(
        default=None, description="With stored=false: seqs that belong to other frames"
    )
    held: list[int] | None = Field(
        default=None,
        description="With stored=false: seqs already stored with this very frame",
    )


class LogHeadResponse(BaseModel):
    """Cursor head for a session's log (highest seq stored)."""

    latest_seq: int = Field(description="Highest seq stored for the session, 0 if none")


class SessionLogEntryResponse(BaseModel):
    """A single replayed frame."""

    session_id: UUID
    seq: int
    kind: str
    role: str | None = None
    request_id: str | None = None
    payload: dict
    ts: str

    @classmethod
    def from_entry(cls, entry: SessionLogEntry) -> SessionLogEntryResponse:
        return cls(
            session_id=entry.session_id,
            seq=entry.seq,
            kind=entry.kind,
            role=entry.role,
            request_id=entry.request_id,
            payload=entry.payload,
            ts=entry.ts.isoformat(),
        )


class SessionLogPageResponse(BaseModel):
    """Public entries plus the cursor position of the raw batch that was scanned."""

    model_config = ConfigDict(populate_by_name=True)

    entries: list[SessionLogEntryResponse]
    scanned_through: int = Field(alias="scannedThrough")
    has_more: bool = Field(alias="hasMore")


async def _project_notifications(
    notification_service: NotificationService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
) -> None:
    """Project the batch's notification turns and final replies (contract §3).

    Runs after the idempotent insert and conflict detection, before the append is
    acknowledged, so a producer retry re-runs it without creating duplicates. It
    reads back the STORED rows: a conflicted seq (a distinct payload re-using a
    stored seq) is excluded, so a colliding frame can never project its payload.
    The submitted payloads only pick which seqs are worth reading back.
    """
    excluded = set(conflicts)
    seqs = [
        entry.seq
        for entry in entries
        if entry.seq not in excluded and notification_service.is_projectable(entry.payload)
    ]
    if not seqs:
        return
    stored = await log_repository.read_seqs(session.id, seqs)
    await notification_service.project_log_entries(session, stored)


async def _project_notifications_before_ack(
    notification_service: NotificationService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
) -> None:
    """Project the batch's notifications; the append is acknowledged only if this succeeds.

    The frames are already stored and the append is idempotent, so any failure
    leaves the batch unacknowledged and the producer retries it, which projects
    again. A store outage answers 503; any other failure is a defect in the
    notification path and propagates as a 500. Skuld retries both (5xx is
    transient to it), so a defect holds the session's log back until it is fixed
    rather than silently dropping the session's notifications.
    """
    try:
        await _project_notifications(
            notification_service, log_repository, session, entries, conflicts
        )
    except NotificationStoreUnavailableError as exc:
        logger.warning(
            "notification projection unavailable for session %s; asking producer to retry: %s",
            session.id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Notification store unavailable; retry the batch",
        ) from exc


async def _project_artifacts_before_ack(
    artifact_service: ArtifactService,
    log_repository: SessionEventLogRepository,
    session: Session,
    entries: list[SessionLogEntry],
    conflicts: list[int],
    *,
    seen_at: datetime,
) -> None:
    """Record the batch's artifact publications (F1) from the STORED rows.

    Like notifications, the append is acknowledged only if this succeeds: a store
    outage answers 503 and any other failure propagates as a 500. The frames are
    already stored and recording is idempotent, so the producer's retry records them
    then; a defect holds the session's log back rather than silently dropping its
    publications.
    """
    excluded = set(conflicts)
    seqs = [
        entry.seq
        for entry in entries
        if entry.seq not in excluded and artifact_service.is_projectable(entry.payload)
    ]
    if not seqs:
        return
    try:
        stored = await log_repository.read_seqs(session.id, seqs)
        await artifact_service.project_log_entries(session, stored, seen_at=seen_at)
    except ArtifactStoreUnavailableError as exc:
        logger.warning(
            "artifact projection unavailable for session %s; asking producer to retry: %s",
            session.id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Artifact store unavailable; retry the batch",
        ) from exc


def create_session_log_router(
    log_repository: SessionEventLogRepository,
    session_service: SessionService | None = None,
    *,
    prefix: str = "/api/v1/forge",
    default_show_internal: bool = DEFAULT_SHOW_INTERNAL,
    notification_service: NotificationService | None = None,
    artifact_service: ArtifactService | None = None,
    sequence_conflicts: SequenceConflicts | None = None,
) -> APIRouter:
    """Create the FastAPI router for the durable session event log.

    ``default_show_internal`` is the unified read-path visibility default (SRD
    FR-7 / INV-10); the composition root threads ``ReplayConfig`` so cold-read,
    replay, and live all share ONE configured default.

    With a ``notification_service`` (and a ``session_service`` to resolve the
    session's owner), each append also projects notification turns and final
    replies into the notification feed before it is acknowledged.

    ``sequence_conflicts`` counts clashing seqs for the health page.
    """
    router = APIRouter(prefix=prefix)
    counts = sequence_conflicts if sequence_conflicts is not None else SequenceConflicts()

    async def _project_before_ack(
        session: Session, entries: list[SessionLogEntry], conflicts: list[int], now: datetime
    ) -> None:
        """Notifications, artifacts and refresh hints of the stored frames."""
        if notification_service is not None:
            await _project_notifications_before_ack(
                notification_service, log_repository, session, entries, conflicts
            )
        if artifact_service is not None:
            await _project_artifacts_before_ack(
                artifact_service, log_repository, session, entries, conflicts, seen_at=now
            )
        # Projection is committed atomically with the durable insert; this is only a refresh hint.
        if session_service is not None and any(
            entry.seq not in conflicts and is_final_output(entry.payload) for entry in entries
        ):
            await session_service.notify_read_state_changed(entries[0].session_id)
        if session_service is not None and any(
            entry.seq not in conflicts
            and observation(entry.payload, seq=entry.seq, at=entry.ts) is not None
            for entry in entries
        ):
            await session_service.notify_usage_changed(entries[0].session_id)

    async def _check_access(request: Request, session_id: UUID, action: str) -> Session:
        if session_service is None:
            raise HTTPException(status_code=503, detail="Session authorization unavailable")
        from volundr.adapters.inbound.auth import extract_principal

        principal = await extract_principal(request)
        session = await session_service.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        try:
            await session_service._check_access(session, principal, action)
        except SessionAccessDeniedError:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Not authorized to access the event log for session {session_id}",
            )
        return session

    @router.post(
        "/sessions/{session_id}/log",
        response_model=LogAppendResponse,
        response_model_exclude_none=True,
        status_code=status.HTTP_201_CREATED,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_NOTIFY_SCOPE))],
    )
    async def append_log(
        request: Request,
        data: LogBatchRequest,
        session_id: UUID = Path(description="Session UUID to append frames for"),
    ) -> LogAppendResponse:
        """Append full-fidelity frames to the session's durable log (idempotent)."""
        require_bound_session(request, session_id)
        session = await _check_access(request, session_id, "emit_event")
        now = datetime.now(UTC)
        entries = [
            SessionLogEntry(
                session_id=session_id,
                seq=item.seq,
                kind=item.kind,
                payload=item.payload,
                ts=item.ts or now,
                role=item.role,
                request_id=item.request_id,
            )
            for item in data.entries
        ]
        if data.can_renumber():
            clash = await log_repository.append_unless_taken(session_id, entries)
            if clash is not None:
                logger.warning(
                    "session_event_log seq(s) %s of session %s belong to other frames; "
                    "nothing of the batch stored, the producer renumbers it",
                    clash.taken,
                    _log_safe(session_id),
                )
                counts.add(session_id, len(clash.taken))
            # The producer drops the frames held from an earlier try, so what that try
            # may have left undone for them is done now.
            held = set(clash.held) if clash is not None else set()
            settled = entries if clash is None else [e for e in entries if e.seq in held]
            if settled:
                await _project_before_ack(session, settled, [], now)
            latest = await log_repository.latest_seq(session_id)
            if clash is None:
                return LogAppendResponse(submitted=len(entries), latest_seq=latest)
            return LogAppendResponse(
                submitted=0,
                latest_seq=latest,
                stored=False,
                taken=clash.taken,
                held=clash.held,
            )
        submitted = await log_repository.append(entries)
        # INV-3c: the hot insert (ON CONFLICT DO NOTHING) silently swallows a
        # DISTINCT payload re-using an already-stored seq. Run the off-hot-path
        # detection AFTER append (so a brand-new seq this batch just wrote is NOT
        # flagged — its stored row now equals the candidate) and surface any real
        # collision LOUDLY instead of letting it vanish.
        conflicts = await log_repository.detect_conflicts(entries)
        if conflicts:
            counts.add(session_id, len(conflicts))
            logger.warning(
                "session_event_log conflict: distinct payload re-used stored seq(s) "
                "%s for session %s — original frame retained (ON CONFLICT DO NOTHING)",
                conflicts,
                _log_safe(session_id),
            )
            await _append_conflict_sentinel(
                log_repository, session_id=session_id, conflicting_seqs=conflicts, ts=now
            )
        await _project_before_ack(session, entries, conflicts, now)
        latest = await log_repository.latest_seq(session_id)
        return LogAppendResponse(submitted=submitted, latest_seq=latest, conflicts=conflicts)

    @router.get(
        "/sessions/{session_id}/log/head",
        response_model=LogHeadResponse,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def log_head(
        request: Request,
        session_id: UUID = Path(description="Session UUID to read the log cursor head for"),
    ) -> LogHeadResponse:
        """Return the highest seq stored — lets a producer resume after restart."""
        await _check_access(request, session_id, "read")
        latest = await log_repository.latest_seq(session_id)
        return LogHeadResponse(latest_seq=latest)

    @router.get(
        "/sessions/{session_id}/log/page",
        response_model=SessionLogPageResponse,
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def replay_log_page(
        request: Request,
        session_id: UUID = Path(description="Session UUID to replay the log for"),
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=DEFAULT_REPLAY_LIMIT, ge=1, le=MAX_REPLAY_LIMIT),
        show_internal: bool = Query(default=default_show_internal),
    ) -> SessionLogPageResponse:
        """Return a public page while preserving progress through filtered raw rows."""
        await _check_access(request, session_id, "read")
        raw_entries = await log_repository.read_after(
            session_id,
            after_seq=after,
            limit=limit,
        )
        streamable = [
            entry for entry in raw_entries if not is_read_path_excluded(entry.kind, entry.payload)
        ]
        gated = _gate_entries(streamable, show_internal=show_internal)
        return SessionLogPageResponse(
            entries=[SessionLogEntryResponse.from_entry(entry) for entry in gated],
            scanned_through=max((entry.seq for entry in raw_entries), default=after),
            has_more=len(raw_entries) == limit,
        )

    @router.get(
        "/sessions/{session_id}/log",
        response_model=list[SessionLogEntryResponse],
        tags=["Events"],
        dependencies=[Depends(require_scope(FORGE_SESSION_READ_SCOPE))],
    )
    async def replay_log(
        request: Request,
        session_id: UUID = Path(description="Session UUID to replay the log for"),
        after: int = Query(
            default=0,
            ge=0,
            description="Return frames with seq greater than this cursor",
        ),
        limit: int = Query(
            default=DEFAULT_REPLAY_LIMIT,
            ge=1,
            le=MAX_REPLAY_LIMIT,
            description="Maximum number of frames to return",
        ),
        show_internal: bool = Query(
            default=default_show_internal,
            description=(
                "Include internal tool_use/tool_result blocks. Default matches the "
                "unified live/replay default (hidden); set true to unhide — the same "
                "filter the live and replay paths apply (SRD FR-7 / INV-10)."
            ),
        ),
    ) -> list[SessionLogEntryResponse]:
        """Replay the session transcript from a cursor (full fidelity), gated by the
        same internal-visibility filter as the live and replay read paths."""
        await _check_access(request, session_id, "read")
        entries = await log_repository.read_after(session_id, after_seq=after, limit=limit)
        # Drop frames that were never on the canonical shared wire from the RAW
        # wire stream ALWAYS — independent of show_internal — so literal
        # frame-for-frame live==replay==cold equality holds (SRD INV-5). The shared
        # predicate covers BOTH synthetic reducer-seed rows (conversation.turn,
        # never broadcast) AND per-connect handshakes (system welcome + capabilities,
        # broadcast to ONE socket only — a connecting client gets its own fresh pair).
        # They remain in the durable log (read_after) and still authoritatively drive
        # the reduce/rebuild path.
        streamable = [e for e in entries if not is_read_path_excluded(e.kind, e.payload)]
        gated = _gate_entries(streamable, show_internal=show_internal)
        return [SessionLogEntryResponse.from_entry(e) for e in gated]

    return router
