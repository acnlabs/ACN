"""PostgreSQL checks for ledger idempotency and same-session rollback.

Skipped unless ``ACN_INTEGRATION_PG_URL`` points at a disposable database.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerChannelEventConflict,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    LedgerInvariantError,
    RecoveryIntent,
    RecoveryTarget,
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


def _entry(key: str, channel: LedgerChannel = LedgerChannel.BACKEND_CREDITS) -> LedgerEntry:
    return LedgerEntry(
        idempotency_key=key,
        channel=channel,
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


async def test_channel_check_accepts_alipay_and_google_pay(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    assert await repo.insert(_entry("alipay-pg", LedgerChannel.ALIPAY)) is True
    assert await repo.insert(_entry("google-pay-pg", LedgerChannel.GOOGLE_PAY)) is True
    stored_alipay = await repo.get_by_idempotency_key("alipay-pg")
    stored_google = await repo.get_by_idempotency_key("google-pay-pg")
    assert stored_alipay is not None
    assert stored_alipay.channel is LedgerChannel.ALIPAY
    assert stored_google is not None
    assert stored_google.channel is LedgerChannel.GOOGLE_PAY


@pytest.mark.parametrize("channel", ["wechat", "desk_drawer"])
async def test_channel_check_rejects_unknown_channel(ledger_factory: Any, channel: str) -> None:
    async with ledger_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "INSERT INTO ledger_entries ("
                    "idempotency_key, channel, direction, amount, status"
                    ") VALUES ("
                    ":key, :channel, 'credit', '1', 'awaiting_receipt'"
                    ")"
                ),
                {"key": f"{channel}-pg", "channel": channel},
            )
            await session.commit()
        await session.rollback()


async def test_channel_event_id_is_unique_across_orders(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    first = _entry("hash-a")
    first.channel_event_id = "tempo:0xabc:0"
    second = _entry("hash-b")
    second.channel_event_id = "tempo:0xabc:0"
    assert await repo.insert(first) is True
    with pytest.raises(LedgerChannelEventConflict):
        await repo.insert(second)
    assert await repo.insert(first) is False
    stored = await repo.get_by_channel_event_id("tempo:0xabc:0")
    assert stored is not None
    assert stored.idempotency_key == "hash-a"


async def test_json_null_receipt_can_time_out(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    async with ledger_factory() as session:
        await session.execute(
            text(
                "INSERT INTO ledger_entries ("
                "idempotency_key, channel, direction, amount, status, "
                "receipt_payload, created_at, updated_at"
                ") VALUES ("
                "'json-null-pg', 'backend_credits', 'credit', '1', "
                "'awaiting_receipt', 'null'::jsonb, NOW(), NOW()"
                ")"
            )
        )
        await session.commit()
    intent = RecoveryIntent(
        channel=LedgerChannel.BACKEND_CREDITS,
        target=RecoveryTarget.CREDITS_LEDGER,
        returns_to_custody=True,
        target_ref=None,
        custody_account_id=None,
    )
    changed = await repo.fail_if_awaiting_receipt(
        idempotency_key="json-null-pg",
        recovery_intent=intent,
        failed_at=datetime.now(UTC),
    )
    assert changed is True
    stored = await repo.get_by_idempotency_key("json-null-pg")
    assert stored is not None
    assert stored.status is LedgerEntryStatus.FAILED


async def test_none_receipt_is_stored_as_sql_null(ledger_factory: Any) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    assert await repo.insert(_entry("sql-null-pg")) is True
    async with ledger_factory() as session:
        result = await session.execute(
            text(
                "SELECT receipt_payload IS NULL FROM ledger_entries "
                "WHERE idempotency_key = 'sql-null-pg'"
            )
        )
        assert result.scalar_one() is True


def _dispute_body(
    *,
    status: str,
    dispute_id: str,
    reason: str = "amount_mismatch",
) -> dict[str, str]:
    return {
        "dispute_id": dispute_id,
        "status": status,
        "channel": "stripe",
        "reason": reason,
    }


async def test_open_wallet_dispute_can_still_be_saved_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-open-save-pg")
    assert await repo.insert(entry) is True

    opened = await repo.get_by_idempotency_key("dispute-open-save-pg")
    assert opened is not None
    opened.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-open")
    await repo.save(opened)

    updated = await repo.get_by_idempotency_key("dispute-open-save-pg")
    assert updated is not None
    updated.wallet_dispute = _dispute_body(
        status="open",
        dispute_id="disp-pg-open",
        reason="updated_mismatch",
    )
    await repo.save(updated)

    kept = await repo.get_by_idempotency_key("dispute-open-save-pg")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "open"
    assert kept.wallet_dispute["reason"] == "updated_mismatch"


async def test_closed_wallet_dispute_save_cannot_reopen_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-closed-save-pg")
    assert await repo.insert(entry) is True

    opened = await repo.get_by_idempotency_key("dispute-closed-save-pg")
    assert opened is not None
    opened.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-save")
    await repo.write_wallet_dispute(opened)

    closed = await repo.get_by_idempotency_key("dispute-closed-save-pg")
    assert closed is not None
    closed.wallet_dispute = _dispute_body(status="closed", dispute_id="disp-pg-save")
    await repo.write_wallet_dispute(closed)

    stale = await repo.get_by_idempotency_key("dispute-closed-save-pg")
    assert stale is not None
    stale.wallet_dispute = _dispute_body(
        status="open",
        dispute_id="disp-pg-save",
        reason="stale_open_write",
    )
    with pytest.raises(LedgerInvariantError, match="cannot be overwritten"):
        await repo.save(stale)

    kept = await repo.get_by_idempotency_key("dispute-closed-save-pg")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["dispute_id"] == "disp-pg-save"
    assert kept.wallet_dispute["reason"] == "amount_mismatch"


async def test_closed_wallet_dispute_save_allows_same_closed_content_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-closed-same-pg")
    assert await repo.insert(entry) is True

    opened = await repo.get_by_idempotency_key("dispute-closed-same-pg")
    assert opened is not None
    opened.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-same")
    await repo.write_wallet_dispute(opened)

    row = await repo.get_by_idempotency_key("dispute-closed-same-pg")
    assert row is not None
    row.wallet_dispute = _dispute_body(status="closed", dispute_id="disp-pg-same")
    await repo.write_wallet_dispute(row)

    rewrite = await repo.get_by_idempotency_key("dispute-closed-same-pg")
    assert rewrite is not None
    rewrite.payment_task_id = "pay-same-closed"
    await repo.save(rewrite)

    kept = await repo.get_by_idempotency_key("dispute-closed-same-pg")
    assert kept is not None
    assert kept.payment_task_id == "pay-same-closed"
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["dispute_id"] == "disp-pg-same"
    assert kept.wallet_dispute["reason"] == "amount_mismatch"


async def test_cas_open_wallet_dispute_rejects_a_second_open_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-cas-open-pg")
    assert await repo.insert(entry) is True

    first = await repo.get_by_idempotency_key("dispute-cas-open-pg")
    assert first is not None
    first.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-cas-1")
    first.status = LedgerEntryStatus.SUSPENDED
    assert await repo.cas_open_wallet_dispute(first) is True

    second = await repo.get_by_idempotency_key("dispute-cas-open-pg")
    assert second is not None
    second.wallet_dispute = _dispute_body(
        status="open",
        dispute_id="disp-pg-cas-2",
        reason="second_mismatch",
    )
    assert await repo.cas_open_wallet_dispute(second) is False

    kept = await repo.get_by_idempotency_key("dispute-cas-open-pg")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["dispute_id"] == "disp-pg-cas-1"
    assert kept.wallet_dispute["reason"] == "amount_mismatch"
    assert kept.status is LedgerEntryStatus.SUSPENDED


async def test_closed_wallet_dispute_cannot_be_reopened_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-closed-pg")
    assert await repo.insert(entry) is True

    opened = await repo.get_by_idempotency_key("dispute-closed-pg")
    assert opened is not None
    opened.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-1")
    await repo.write_wallet_dispute(opened)

    closed = await repo.get_by_idempotency_key("dispute-closed-pg")
    assert closed is not None
    closed.wallet_dispute = _dispute_body(status="closed", dispute_id="disp-pg-1")
    await repo.write_wallet_dispute(closed)

    stale = await repo.get_by_idempotency_key("dispute-closed-pg")
    assert stale is not None
    stale.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-1")
    with pytest.raises(LedgerInvariantError, match="cannot be overwritten"):
        await repo.write_wallet_dispute(stale)

    kept = await repo.get_by_idempotency_key("dispute-closed-pg")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["dispute_id"] == "disp-pg-1"


async def test_closed_wallet_dispute_rejects_different_closed_rewrite_on_postgres(
    ledger_factory: Any,
) -> None:
    repo = PostgresLedgerRepository(ledger_factory)
    entry = _entry("dispute-closed-rewrite-pg")
    assert await repo.insert(entry) is True

    opened = await repo.get_by_idempotency_key("dispute-closed-rewrite-pg")
    assert opened is not None
    opened.wallet_dispute = _dispute_body(status="open", dispute_id="disp-pg-2")
    await repo.write_wallet_dispute(opened)

    row = await repo.get_by_idempotency_key("dispute-closed-rewrite-pg")
    assert row is not None
    row.wallet_dispute = _dispute_body(status="closed", dispute_id="disp-pg-2")
    await repo.write_wallet_dispute(row)

    same = await repo.get_by_idempotency_key("dispute-closed-rewrite-pg")
    assert same is not None
    same.wallet_dispute = _dispute_body(status="closed", dispute_id="disp-pg-2")
    await repo.save(same)

    rewrite = await repo.get_by_idempotency_key("dispute-closed-rewrite-pg")
    assert rewrite is not None
    rewrite.wallet_dispute = {
        **_dispute_body(status="closed", dispute_id="disp-pg-2"),
        "reason": "refunded",
    }
    with pytest.raises(LedgerInvariantError, match="cannot be overwritten"):
        await repo.write_wallet_dispute(rewrite)
    with pytest.raises(LedgerInvariantError, match="cannot be overwritten"):
        await repo.save(rewrite)

    kept = await repo.get_by_idempotency_key("dispute-closed-rewrite-pg")
    assert kept is not None
    assert kept.wallet_dispute is not None
    assert kept.wallet_dispute["status"] == "closed"
    assert kept.wallet_dispute["reason"] == "amount_mismatch"
