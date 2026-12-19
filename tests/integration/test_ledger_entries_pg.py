"""PostgreSQL checks for ledger idempotency and same-session rollback.

Skipped unless ``ACN_INTEGRATION_PG_URL`` points at a disposable database.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
)
from acn.infrastructure.persistence.postgres.ledger_repository import (
    PostgresLedgerRepository,
)
from acn.infrastructure.persistence.postgres.models import LedgerEntryModel
from acn.infrastructure.persistence.postgres.unit_of_work import PostgresUnitOfWork

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("ACN_INTEGRATION_PG_URL"),
        reason="needs ACN_INTEGRATION_PG_URL pointing at a disposable async PG",
    ),
]


@pytest.fixture
async def ledger_factory() -> Any:
    url = os.environ["ACN_INTEGRATION_PG_URL"]
    engine = create_async_engine(url, future=True, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: LedgerEntryModel.__table__.drop(sync_conn, checkfirst=True)
        )
        await conn.run_sync(
            lambda sync_conn: LedgerEntryModel.__table__.create(sync_conn, checkfirst=True)
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _entry(key: str) -> LedgerEntry:
    return LedgerEntry(
        idempotency_key=key,
        channel=LedgerChannel.BACKEND_CREDITS,
        direction=LedgerDirection.CREDIT,
        amount="3",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        task_id="task-pg",
    )


async def _count(factory: Any) -> int:
    async with factory() as session:
        result = await session.execute(select(func.count()).select_from(LedgerEntryModel))
        return int(result.scalar_one())


async def test_duplicate_idempotency_key_inserts_one_row(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    assert await repo.insert(_entry("idem-pg")) is True
    assert await repo.insert(_entry("idem-pg")) is False
    assert await _count(ledger_factory) == 1


async def test_unit_of_work_rollback_drops_the_ledger_row(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    uow = PostgresUnitOfWork(ledger_factory)
    with pytest.raises(RuntimeError, match="boom"):
        async with uow.transaction() as session:
            assert await repo.insert(_entry("rollback-pg"), session=session) is True
            raise RuntimeError("boom")
    assert await _count(ledger_factory) == 0


async def test_suspended_status_round_trips(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("suspended-pg")
    entry.status = LedgerEntryStatus.SUSPENDED
    assert await repo.insert(entry) is True
    stored = await repo.get_by_idempotency_key("suspended-pg")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.SUSPENDED
    listed = await repo.list_by_channel(LedgerChannel.BACKEND_CREDITS.value)
    assert [row.idempotency_key for row in listed] == ["suspended-pg"]
    by_key = await repo.list_by_idempotency_keys(["suspended-pg", "missing"])
    assert [row.idempotency_key for row in by_key] == ["suspended-pg"]


async def test_committed_unit_of_work_keeps_the_row(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    uow = PostgresUnitOfWork(ledger_factory)
    async with uow.transaction() as session:
        assert await repo.insert(_entry("kept-pg"), session=session) is True
    stored = await repo.get_by_idempotency_key("kept-pg")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.AWAITING_RECEIPT
    assert stored.created_at is not None
    assert stored.created_at.tzinfo is not None
    assert stored.created_at <= datetime.now(UTC)
