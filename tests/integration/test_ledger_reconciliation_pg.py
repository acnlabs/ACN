"""PostgreSQL store for matched reconciliation rows.

Skipped unless ``ACN_INTEGRATION_PG_URL`` points at a disposable database.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from acn.infrastructure.persistence.postgres.models import LedgerReconciliationEntryModel
from acn.infrastructure.persistence.postgres.reconciliation_entry_repository import (
    PostgresReconciliationEntryRepository,
)
from acn.services.ledger_reconciliation import ReconciliationEntry

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("ACN_INTEGRATION_PG_URL"),
        reason="needs ACN_INTEGRATION_PG_URL pointing at a disposable async PG",
    ),
]

_MATCHED_AT = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


@pytest.fixture
async def reconciliation_factory() -> Any:
    url = os.environ["ACN_INTEGRATION_PG_URL"]
    engine = create_async_engine(url, future=True, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: LedgerReconciliationEntryModel.__table__.drop(
                sync_conn, checkfirst=True
            )
        )
        await conn.run_sync(
            lambda sync_conn: LedgerReconciliationEntryModel.__table__.create(
                sync_conn, checkfirst=True
            )
        )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def test_matched_row_is_stored(reconciliation_factory: Any) -> None:
    repo = PostgresReconciliationEntryRepository(reconciliation_factory)
    entry = ReconciliationEntry(
        entry_id="idem-match",
        channel="stripe",
        channel_reference="ch_1",
        matched_at=_MATCHED_AT,
        account_identifier=None,
    )
    await repo.add(entry)
    stored = await repo.list_entries()
    assert len(stored) == 1
    assert stored[0].entry_id == "idem-match"
    assert stored[0].channel == "stripe"
    assert stored[0].channel_reference == "ch_1"
    assert stored[0].matched_at == _MATCHED_AT
    assert stored[0].account_identifier is None
    assert await repo.latest_matched_at(channel="stripe", account_identifier="acct") is None

    named = ReconciliationEntry(
        entry_id="idem-named",
        channel="stripe",
        channel_reference="ch_2",
        matched_at=_MATCHED_AT,
        account_identifier="acct",
    )
    await repo.add(named)
    assert await repo.latest_matched_at(channel="stripe", account_identifier="acct") == _MATCHED_AT
