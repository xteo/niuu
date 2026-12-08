"""Attachment thumbnail adapters (LEX-3062): the SQL behind the thumbnail repository with
a mocked asyncpg boundary, the thumbnail columns on the attachment reads and writes,
the config, the composition and migration 000100."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from niuu.domain.notifications import AttachmentKind
from tests.test_adapters.test_notification_attachments_adapters import _attachment, _row
from tests.test_adapters.test_postgres_notifications import (
    OWNER,
    _candidate,
    _fetch_by_sql,
    _notification_row,
    _pool,
)
from volundr.adapters.outbound.postgres_notifications import (
    CLAIM_PENDING_THUMBS_SQL,
    INSERT_ATTACHMENT_SQL,
    MARK_THUMB_READY_SQL,
    MARK_THUMB_SETTLED_SQL,
    SELECT_THUMB_SQL,
    PostgresNotificationRepository,
    PostgresNotificationThumbnailRepository,
)
from volundr.config import NotificationThumbnailsConfig, Settings
from volundr.domain.notifications import (
    NotificationAttachmentState,
    NotificationQuery,
    NotificationThumbState,
    PendingAttachmentThumb,
    RenderedThumbnail,
    ThumbnailOutcome,
    initial_thumb_state,
)
from volundr.notification_composition import create_notification_thumbnail_worker

ROOT = Path(__file__).parents[2]
UP = ROOT / "migrations" / "000100_forge_notification_attachment_thumbs.up.sql"
DOWN = ROOT / "migrations" / "000100_forge_notification_attachment_thumbs.down.sql"
THUMB = b"\xff\xd8\xff\xe0thumb"


def _pending(**overrides) -> PendingAttachmentThumb:
    values = {
        "notification_id": uuid4(),
        "index": 1,
        "kind": AttachmentKind.PDF,
        "mime": "application/pdf",
        "name": "notes.pdf",
        "sha256": "a" * 64,
        "attempts": 2,
    }
    return PendingAttachmentThumb(**{**values, **overrides})


class TestInitialState:
    @pytest.mark.parametrize("kind", ["image", "pdf", "html", "markdown"])
    def test_renderable_kinds_start_pending(self, kind):
        assert (
            initial_thumb_state(AttachmentKind(kind), NotificationAttachmentState.READY)
            is NotificationThumbState.PENDING
        )

    @pytest.mark.parametrize("kind", ["text", "media", "office", "other"])
    def test_other_kinds_have_none(self, kind):
        assert (
            initial_thumb_state(AttachmentKind(kind), NotificationAttachmentState.READY)
            is NotificationThumbState.NONE
        )

    def test_a_missing_attachment_has_none(self):
        assert (
            initial_thumb_state(AttachmentKind.PDF, NotificationAttachmentState.MISSING)
            is NotificationThumbState.NONE
        )


class TestAttachmentColumns:
    async def test_project_writes_the_thumb_state(self):
        pool, conn = _pool()
        attachment = _attachment(thumb_state=NotificationThumbState.PENDING)
        candidate = _candidate("a").model_copy(update={"attachments": [attachment]})
        conn.fetchrow.return_value = _notification_row(candidate, 1)
        await PostgresNotificationRepository(pool).project([candidate])
        [call] = [c for c in conn.executemany.await_args_list if c.args[0] == INSERT_ATTACHMENT_SQL]
        [args] = call.args[1]
        assert args[14] == "pending"
        assert INSERT_ATTACHMENT_SQL.count("$") == 15

    async def test_reads_carry_the_thumbnail_but_never_its_bytes(self):
        pool, _ = _pool()
        candidate = _candidate("a")
        ready = _attachment()
        row = {
            **_row(candidate.id, ready),
            "thumb_state": "ready",
            "thumb_mime": "image/jpeg",
            "thumb_size": len(THUMB),
            "thumb_sha256": "c" * 64,
            "poster_w": 768,
            "poster_h": 1024,
            "thumb_error": None,
        }
        _fetch_by_sql(pool, [_notification_row(candidate, 1)], attachment_rows=[row])
        page = await PostgresNotificationRepository(pool).list_feed(
            OWNER, NotificationQuery(limit=5), read_through_seq=0
        )
        [attachment] = page.items[0].attachments
        assert attachment.thumb_ready
        assert (attachment.poster_w, attachment.poster_h) == (768, 1024)
        wire = page.items[0].wire()["attachments"][0]
        assert wire["thumb_url"] == (
            f"/api/v1/forge/notifications/{candidate.id}/attachments/0/thumb"
        )
        assert wire["poster"] == {"w": 768, "h": 1024}
        from volundr.adapters.outbound.postgres_notifications import SELECT_ATTACHMENTS_SQL

        assert re.search(r"\bthumb\b(?!_)", SELECT_ATTACHMENTS_SQL) is None

    async def test_a_row_without_thumb_columns_reads_as_none(self):
        pool, _ = _pool()
        candidate = _candidate("a")
        _fetch_by_sql(
            pool,
            [_notification_row(candidate, 1)],
            attachment_rows=[_row(candidate.id, _attachment())],
        )
        page = await PostgresNotificationRepository(pool).list_feed(
            OWNER, NotificationQuery(limit=5), read_through_seq=0
        )
        [attachment] = page.items[0].attachments
        assert attachment.thumb_state is NotificationThumbState.NONE
        assert page.items[0].wire()["attachments"][0]["thumb_url"] is None


class TestThumbnailRepository:
    async def test_claim_leases_pending_rows_oldest_first(self):
        pool, _ = _pool()
        nid = uuid4()
        pool.fetch.return_value = [
            {
                "notification_id": nid,
                "idx": 0,
                "kind": "markdown",
                "mime": "text/markdown",
                "name": "d.md",
                "sha256": "a" * 64,
                "thumb_attempts": 1,
            }
        ]
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        [claimed] = await repository.claim_pending(limit=4, lease_seconds=30)
        assert claimed == PendingAttachmentThumb(
            notification_id=nid,
            index=0,
            kind=AttachmentKind.MARKDOWN,
            mime="text/markdown",
            name="d.md",
            sha256="a" * 64,
            attempts=1,
        )
        assert pool.fetch.await_args.args == (CLAIM_PENDING_THUMBS_SQL, 4, 30.0)
        assert "FOR UPDATE SKIP LOCKED" in CLAIM_PENDING_THUMBS_SQL
        assert "thumb_state = 'pending'" in CLAIM_PENDING_THUMBS_SQL

    async def test_claim_refuses_bad_bounds(self):
        pool, _ = _pool()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        with pytest.raises(ValueError, match="limit"):
            await repository.claim_pending(limit=0, lease_seconds=1)
        with pytest.raises(ValueError, match="lease"):
            await repository.claim_pending(limit=1, lease_seconds=0)
        with pytest.raises(ValueError, match="max_error_chars"):
            PostgresNotificationThumbnailRepository(pool, max_error_chars=0)

    async def test_mark_ready_stores_bytes_digest_and_poster_fenced(self):
        pool, _ = _pool()
        pool.execute.return_value = "UPDATE 1"
        pending = _pending()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        thumb = RenderedThumbnail(mime="image/jpeg", width=768, height=1024, content=THUMB)
        assert await repository.mark_ready(pending, thumb)
        assert pool.execute.await_args.args == (
            MARK_THUMB_READY_SQL,
            pending.notification_id,
            1,
            2,
            THUMB,
            "image/jpeg",
            len(THUMB),
            hashlib.sha256(THUMB).hexdigest(),
            768,
            1024,
        )
        assert "thumb_attempts = $3 AND thumb_state = 'pending'" in MARK_THUMB_READY_SQL
        pool.execute.return_value = "UPDATE 0"
        assert not await repository.mark_ready(pending, thumb)

    async def test_mark_settled_scrubs_and_bounds_the_reason(self):
        pool, _ = _pool()
        pool.execute.return_value = "UPDATE 1"
        pending = _pending()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=8)
        assert await repository.mark_settled(
            pending, outcome=ThumbnailOutcome.NONE, error="too\x00 large by far"
        )
        args = pool.execute.await_args.args
        assert args[:5] == (MARK_THUMB_SETTLED_SQL, pending.notification_id, 1, 2, "none")
        assert args[5] == "too� lar"

    async def test_get_thumb_only_when_ready(self):
        pool, _ = _pool()
        nid = uuid4()
        repository = PostgresNotificationThumbnailRepository(pool, max_error_chars=100)
        assert await repository.get_thumb(nid, 0) is None
        pool.fetchrow.return_value = {
            "thumb_mime": "image/jpeg",
            "thumb_sha256": "c" * 64,
            "thumb": memoryview(THUMB),
        }
        thumb = await repository.get_thumb(nid, 0)
        assert (thumb.mime, thumb.sha256, thumb.content) == ("image/jpeg", "c" * 64, THUMB)
        assert pool.fetchrow.await_args.args == (SELECT_THUMB_SQL, nid, 0)
        assert "thumb_state = 'ready'" in SELECT_THUMB_SQL


class TestConfigAndComposition:
    def test_defaults_follow_the_design(self):
        config = Settings().notifications.attachments.thumbnails
        assert config.enabled is True
        assert config.render_timeout_seconds == 1.0
        assert config.max_edge == 1024
        assert config.max_bytes == 512 * 1024
        assert (config.viewport_width, config.viewport_height) == (1024, 1366)
        assert config.chromium_sandbox is True

    def test_the_lease_must_outlast_a_render(self):
        with pytest.raises(ValidationError, match="lease_seconds"):
            NotificationThumbnailsConfig(render_timeout_seconds=5, lease_seconds=5)

    def test_the_lowest_quality_must_not_exceed_the_first(self):
        with pytest.raises(ValidationError, match="min_jpeg_quality"):
            NotificationThumbnailsConfig(jpeg_quality=50, min_jpeg_quality=60)

    def test_off_when_attachments_are_off_or_without_a_store(self):
        pinned = AsyncMock(return_value=None)
        no_attachments = Settings(notifications={"attachments": {"enabled": False}})
        for settings, path in ((no_attachments, pinned), (Settings(), None)):
            assert (
                create_notification_thumbnail_worker(
                    settings,
                    MagicMock(),
                    notifications=MagicMock(),
                    pinned_path=path,
                    broadcaster=None,
                )
                is None
            )

    def test_rendering_off_keeps_the_repository_without_a_worker(self):
        off = Settings(notifications={"attachments": {"thumbnails": {"enabled": False}}})
        built = create_notification_thumbnail_worker(
            off,
            MagicMock(),
            notifications=MagicMock(),
            pinned_path=AsyncMock(return_value=None),
            broadcaster=None,
        )
        assert built is not None
        repository, worker = built
        assert isinstance(repository, PostgresNotificationThumbnailRepository)
        assert worker is None

    def test_builds_the_repository_and_worker_from_config(self, tmp_path):
        settings = Settings(
            notifications={
                "attachments": {
                    "thumbnails": {
                        "work_dir": str(tmp_path / "thumbs"),
                        "max_concurrent_renders": 3,
                        "render_timeout_seconds": 2.0,
                    }
                }
            }
        )
        built = create_notification_thumbnail_worker(
            settings,
            MagicMock(),
            notifications=MagicMock(),
            pinned_path=AsyncMock(return_value=None),
            broadcaster=None,
        )
        assert built is not None
        repository, worker = built
        assert isinstance(repository, PostgresNotificationThumbnailRepository)
        assert worker._settings.max_concurrent_renders == 3
        assert worker._settings.render_timeout_seconds == 2.0
        assert (tmp_path / "thumbs" / "home").is_dir()
        assert worker.health()["renderer"]["timeout_seconds"] == 2.0


class TestMigration:
    def test_additive_idempotent_and_constrained(self):
        up = UP.read_text()
        assert re.findall(r"CREATE (?:TABLE|INDEX)\b(?! IF NOT EXISTS)", up) == []
        assert re.findall(r"ADD COLUMN\b(?! IF NOT EXISTS)", up) == []
        assert "thumb_state VARCHAR(16) NOT NULL DEFAULT 'none'" in up
        assert "CHECK (thumb_state IN ('pending', 'ready', 'failed', 'none'))" in up
        assert "IF NOT EXISTS (\n        SELECT 1 FROM pg_constraint" in up
        assert "WHERE thumb_state = 'pending'" in up
        # 000099 created the bytes, type and poster columns; this one does not again.
        assert "ADD COLUMN IF NOT EXISTS thumb BYTEA" not in up

    def test_down_reverses_up(self):
        down = DOWN.read_text()
        for column in (
            "thumb_state",
            "thumb_size",
            "thumb_sha256",
            "thumb_error",
            "thumb_attempts",
            "thumb_lease_until",
            "thumb_updated_at",
        ):
            assert f"DROP COLUMN IF EXISTS {column}" in down
        assert "DROP INDEX IF EXISTS idx_forge_notification_attachments_thumb_pending" in down
        assert "DROP CONSTRAINT IF EXISTS forge_notification_attachments_thumb_state_check" in down
        assert "SET thumb = NULL" in down
