"""LEX-3096 against a real PostgreSQL: migration 000103 and the display-name writes.

Each test runs in one transaction that is rolled back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.integration.pool_wrapper import TransactionalPool
from volundr.adapters.outbound.postgres import PostgresSessionRepository
from volundr.domain.models import Session

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"
UP = (MIGRATIONS / "000103_session_display_name.up.sql").read_text()
DOWN = (MIGRATIONS / "000103_session_display_name.down.sql").read_text()


async def _column(pool: TransactionalPool) -> tuple[str, str] | None:
    row = await pool.fetchrow(
        """SELECT data_type, is_nullable FROM information_schema.columns
           WHERE table_name = 'sessions' AND column_name = 'display_name'"""
    )
    return (row["data_type"], row["is_nullable"]) if row is not None else None


class TestMigration:
    async def test_schema(self, txn_pool):
        assert await _column(txn_pool) == ("text", "YES")

    async def test_up_down_up(self, txn_pool):
        await txn_pool.execute(UP)  # idempotent on the migrated schema
        await txn_pool.execute(DOWN)
        assert await _column(txn_pool) is None
        await txn_pool.execute(DOWN)  # idempotent too
        await txn_pool.execute(UP)
        await txn_pool.execute(UP)
        assert await _column(txn_pool) == ("text", "YES")


class TestRepository:
    async def test_set_clear_and_generic_update_keeps_it(self, txn_pool):
        repo = PostgresSessionRepository(txn_pool)
        session = await repo.create(Session(name="lexi-trainer", model="m"))
        assert (await repo.get(session.id)).display_name is None
        stale = await repo.get(session.id)

        later = datetime.now(UTC) + timedelta(minutes=5)
        stored = await repo.update_description(session.id, {"display_name": "Trainer"}, later)
        assert stored.display_name == "Trainer" and stored.name == "lexi-trainer"
        assert stored.updated_at == later

        same = await repo.update_description(
            session.id, {"display_name": "Trainer"}, later + timedelta(minutes=1)
        )
        assert same.updated_at == later  # unchanged value: no bump

        others = await repo.update_description(session.id, {"short_description": "x"}, later)
        assert others.display_name == "Trainer"  # not sent: kept

        saved = await repo.update(stale.model_copy(update={"message_count": 3}))
        assert saved.display_name == "Trainer"  # a stale generic save cannot clear it
        assert (await repo.get(session.id)).display_name == "Trainer"
        listed = [s for s in await repo.list() if s.id == session.id]
        assert [s.display_name for s in listed] == ["Trainer"]

        cleared = await repo.update_description(session.id, {"display_name": None}, later)
        assert cleared.display_name is None
        assert (await repo.get(session.id)).display_name is None
