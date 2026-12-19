"""ADR-0017 ledger entry clocks: park, backfill, idempotency, timeout."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from acn.config import Settings
from acn.core.entities.ledger_entry import (
    ChannelReceipt,
    LedgerChannel,
    LedgerDirection,
    LedgerEntry,
    LedgerEntryStatus,
    LedgerInvariantError,
    RecoveryIntent,
    RecoveryTarget,
    recovery_intent_for,
)
from acn.core.entities.task import Task, TaskStatus
from acn.core.interfaces.settlement_outbox_repository import SettlementEvent
from acn.core.interfaces.task_repository import ITaskRepository
from acn.infrastructure.persistence.non_durable_ledger import (
    LedgerNotDurableError,
    NonDurableLedgerRepository,
)
from acn.infrastructure.persistence.postgres.ledger_repository import (
    PostgresLedgerRepository,
    fail_awaiting_statement,
    ledger_insert_statement,
)
from acn.infrastructure.persistence.postgres.models import (
    LedgerEntryModel,
    LedgerReconciliationEntryModel,
)
from acn.infrastructure.task_pool import TaskPool
from acn.services.ledger_service import (
    LedgerExpiryUnconfigured,
    LedgerService,
    deadline_for_max_age,
    entry_for_settlement_event,
)
from acn.services.stripe_receipt import FakeStripeAuthority, StripeReceipt
from acn.services.task_service import TaskService
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
_CUSTODY = "custody-real-1"
_STRIPE_PI = "pi_receipt_1"


def _stripe_authority(*, status: str = "succeeded", amount: str = "42.50") -> FakeStripeAuthority:
    authority = FakeStripeAuthority(default_status=status)
    authority.seed(
        StripeReceipt(
            payment_intent_id=_STRIPE_PI,
            charge_id="ch_receipt_1",
            amount=amount,
            currency="usd",
            status=status,
        )
    )
    return authority


def _service(
    authority: FakeStripeAuthority | None = None,
) -> tuple[LedgerService, InMemoryLedgerRepository]:
    repo = InMemoryLedgerRepository()
    return LedgerService(repo, stripe_authority=authority or _stripe_authority()), repo


def _receipt(**overrides: Any) -> ChannelReceipt:
    values: dict[str, Any] = {
        "idempotency_key": "receipt-1",
        "channel": LedgerChannel.STRIPE,
        "direction": LedgerDirection.CREDIT,
        "amount": "42.50",
        "channel_succeeded": True,
        "custody_account_id": _CUSTODY,
        "payment_task_id": "pay-1",
        "billing_transaction_id": "bill-1",
        "task_id": "task-1",
        "channel_target_ref": _STRIPE_PI,
        "amount_unit": "usd",
    }
    values.update(overrides)
    return ChannelReceipt(**values)


def _entry(**overrides: Any) -> LedgerEntry:
    values: dict[str, Any] = {
        "idempotency_key": "entry-1",
        "channel": LedgerChannel.BACKEND_CREDITS,
        "direction": LedgerDirection.CREDIT,
        "amount": "10",
        "status": LedgerEntryStatus.AWAITING_RECEIPT,
        "created_at": _NOW - timedelta(hours=2),
        "updated_at": _NOW - timedelta(hours=2),
    }
    values.update(overrides)
    return LedgerEntry(**values)


def _event(
    event_id: str = "same-key",
    reward: str = "10",
    currency: str = "credits",
) -> SettlementEvent:
    return SettlementEvent(
        event_id=event_id,
        task_id="task-saga",
        trigger="review_pass",
        payload={
            "task_id": "task-saga",
            "reward": reward,
            "reward_currency": currency,
            "payment_task_id": "pay-saga-1",
        },
    )


class TestReceiptBackfill:
    async def test_arrival_stays_unfilled_until_backfill(self) -> None:
        service, repo = _service()
        receipt = _receipt(channel_succeeded=True)

        parked = await service.note_receipt_arrived(receipt, now=_NOW)

        assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
        assert parked.status is not LedgerEntryStatus.SUCCEEDED
        assert parked.receipt_payload is not None
        assert parked.receipt_payload["channel_succeeded"] is True
        assert repo.stored_count() == 1

        filled = await service.backfill_from_receipt(receipt, now=_NOW)

        assert filled.status is LedgerEntryStatus.SUCCEEDED
        assert filled.amount == "42.50"
        assert filled.billing_transaction_id == "bill-1"
        assert filled.payment_task_id == "pay-1"
        assert filled.backfilled_at == _NOW
        assert repo.stored_count() == 1
        again = await service.note_receipt_arrived(receipt, now=_NOW)
        assert again.status is LedgerEntryStatus.SUCCEEDED
        assert repo.stored_count() == 1

    async def test_backfill_of_failed_channel_records_failure(self) -> None:
        service, repo = _service(_stripe_authority(status="canceled"))
        receipt = _receipt(channel_succeeded=False, idempotency_key="fail-ch")
        await service.note_receipt_arrived(receipt, now=_NOW)

        filled = await service.backfill_from_receipt(receipt, now=_NOW)

        assert filled.status is LedgerEntryStatus.FAILED
        assert filled.recovery_intent is None
        assert repo.stored_count() == 1

    async def test_insert_refuses_succeeded(self) -> None:
        _, repo = _service()
        entry = _entry(status=LedgerEntryStatus.SUCCEEDED)
        with pytest.raises(LedgerInvariantError):
            await repo.insert(entry)
        assert repo.stored_count() == 0


class TestIdempotency:
    async def test_same_key_retry_does_not_insert_a_second_row(self) -> None:
        service, repo = _service()
        receipt = _receipt(idempotency_key="idem-1")

        first = await service.note_receipt_arrived(receipt, now=_NOW)
        second = await service.note_receipt_arrived(receipt, now=_NOW)

        assert first.idempotency_key == second.idempotency_key
        assert second.status is LedgerEntryStatus.RECEIPT_UNFILLED
        assert repo.stored_count() == 1

    async def test_settlement_key_retry_does_not_duplicate(self) -> None:
        _, repo = _service()
        entry = entry_for_settlement_event(_event("shared-with-outbox"))
        assert entry is not None
        assert entry.idempotency_key == "shared-with-outbox"
        assert entry.status is LedgerEntryStatus.AWAITING_RECEIPT

        assert await repo.insert(entry) is True
        assert await repo.insert(entry) is False
        assert repo.stored_count() == 1

    def test_zero_reward_and_unknown_currency_skip_the_row(self) -> None:
        assert entry_for_settlement_event(_event(reward="0")) is None
        assert entry_for_settlement_event(_event(currency="USD")) is None


class TestTimeout:
    async def test_missing_receipt_expires_and_parked_receipt_does_not(self) -> None:
        service, repo = _service()
        deadline = _NOW - timedelta(milliseconds=1)
        await repo.insert(
            _entry(
                idempotency_key="old-await",
                created_at=_NOW - timedelta(hours=2),
            )
        )
        await repo.insert(
            _entry(
                idempotency_key="fresh-await",
                created_at=_NOW,
                updated_at=_NOW,
            )
        )
        await repo.insert(
            _entry(
                idempotency_key="old-unfilled",
                status=LedgerEntryStatus.RECEIPT_UNFILLED,
                created_at=_NOW - timedelta(hours=3),
                custody_account_id=_CUSTODY,
            )
        )

        failed = await service.expire_pending(now=_NOW, deadline=deadline)

        assert [row.idempotency_key for row in failed] == ["old-await"]
        expired = await repo.get_by_idempotency_key("old-await")
        assert expired is not None
        assert expired.status is LedgerEntryStatus.FAILED
        assert expired.recovery_intent is not None
        assert expired.recovery_intent.target is RecoveryTarget.CREDITS_LEDGER

        fresh = await repo.get_by_idempotency_key("fresh-await")
        assert fresh is not None
        assert fresh.status is LedgerEntryStatus.AWAITING_RECEIPT

        parked = await repo.get_by_idempotency_key("old-unfilled")
        assert parked is not None
        assert parked.status is LedgerEntryStatus.RECEIPT_UNFILLED
        assert parked.recovery_intent is None
        assert repo.stored_count() == 3

        again = await service.expire_pending(now=_NOW, deadline=deadline)
        assert again == []
        assert repo.stored_count() == 3

    async def test_suspended_and_held_receipt_are_not_failed(self) -> None:
        service, repo = _service()
        deadline = _NOW - timedelta(milliseconds=1)
        old = _NOW - timedelta(hours=5)
        await repo.insert(
            _entry(
                idempotency_key="hung",
                status=LedgerEntryStatus.SUSPENDED,
                created_at=old,
                updated_at=old,
            )
        )
        await repo.insert(
            _entry(
                idempotency_key="held",
                receipt_payload={"idempotency_key": "held", "channel_succeeded": True},
                created_at=old,
                updated_at=old,
            )
        )
        await repo.insert(_entry(idempotency_key="old-await", created_at=old, updated_at=old))
        receipt = _receipt(
            idempotency_key="hung",
            channel=LedgerChannel.BACKEND_CREDITS,
            direction=LedgerDirection.CREDIT,
            amount="10",
            amount_unit=None,
            custody_account_id=None,
            payment_task_id=None,
            billing_transaction_id=None,
            task_id=None,
            channel_target_ref=None,
            channel_succeeded=True,
        )

        held_receipt = await service.note_receipt_arrived(receipt, now=_NOW)
        assert held_receipt.status is LedgerEntryStatus.SUSPENDED
        assert held_receipt.receipt_payload is not None
        assert held_receipt.status is not LedgerEntryStatus.SUCCEEDED

        failed = await service.expire_pending(now=_NOW, deadline=deadline)
        assert [row.idempotency_key for row in failed] == ["old-await"]
        hung = await repo.get_by_idempotency_key("hung")
        assert hung is not None
        assert hung.status is LedgerEntryStatus.SUSPENDED
        kept = await repo.get_by_idempotency_key("held")
        assert kept is not None
        assert kept.status is LedgerEntryStatus.AWAITING_RECEIPT
        assert kept.receipt_payload is not None
        assert (
            await repo.fail_if_awaiting_receipt(
                idempotency_key="hung",
                recovery_intent=recovery_intent_for(hung),
                failed_at=_NOW,
            )
            is False
        )
        assert (
            await repo.fail_if_awaiting_receipt(
                idempotency_key="held",
                recovery_intent=recovery_intent_for(kept),
                failed_at=_NOW,
            )
            is False
        )

        hung.release_suspension(prior_status=LedgerEntryStatus.AWAITING_RECEIPT.value, now=_NOW)
        await repo.save(hung)
        assert await service.expire_pending(now=_NOW, deadline=deadline) == []
        released = await repo.get_by_idempotency_key("hung")
        assert released is not None
        assert released.status is LedgerEntryStatus.AWAITING_RECEIPT
        assert released.receipt_payload is not None
        filled = await service.backfill_from_receipt(receipt, now=_NOW)
        assert filled.status is LedgerEntryStatus.SUCCEEDED


class TestRecoveryBranches:
    async def test_external_channels_do_not_return_to_custody(self) -> None:
        service, repo = _service()
        deadline = _NOW - timedelta(milliseconds=1)
        specs = (
            (
                LedgerChannel.STRIPE,
                "stripe-key",
                _CUSTODY,
                RecoveryTarget.CHANNEL_REFUND,
                "stripe",
                False,
            ),
            (
                LedgerChannel.PAYPAL,
                "paypal-key",
                _CUSTODY,
                RecoveryTarget.CHANNEL_REFUND,
                "paypal",
                False,
            ),
            (
                LedgerChannel.ON_CHAIN,
                "chain-key",
                "0xcontract",
                RecoveryTarget.ON_CHAIN,
                "0xcontract",
                False,
            ),
            (
                LedgerChannel.BACKEND_CREDITS,
                "credits-key",
                None,
                RecoveryTarget.CREDITS_LEDGER,
                None,
                True,
            ),
        )
        for channel, key, target_ref, _expected_target, _expected_ref, _custody in specs:
            await repo.insert(
                _entry(
                    idempotency_key=key,
                    channel=channel,
                    custody_account_id=_CUSTODY,
                    channel_target_ref=target_ref,
                    created_at=_NOW - timedelta(hours=1),
                )
            )

        failed = await service.expire_pending(now=_NOW, deadline=deadline)
        by_key = {row.idempotency_key: row for row in failed}
        assert set(by_key) == {"stripe-key", "paypal-key", "chain-key", "credits-key"}

        for channel, key, _target_ref, expected_target, expected_ref, returns in specs:
            intent = by_key[key].recovery_intent
            assert intent is not None
            assert intent.channel is channel
            assert intent.target is expected_target
            assert intent.target_ref == expected_ref
            assert intent.returns_to_custody is returns
            payload = intent.to_dict()
            assert payload["target"] != "custody_account"
            if channel in (LedgerChannel.STRIPE, LedgerChannel.PAYPAL, LedgerChannel.ON_CHAIN):
                assert intent.custody_account_id is None
                assert _CUSTODY not in payload.values()
            else:
                assert intent.custody_account_id == _CUSTODY

    @pytest.mark.parametrize(
        "channel",
        [LedgerChannel.STRIPE, LedgerChannel.PAYPAL, LedgerChannel.ON_CHAIN],
    )
    def test_external_intent_cannot_name_custody(self, channel: LedgerChannel) -> None:
        target = (
            RecoveryTarget.ON_CHAIN
            if channel is LedgerChannel.ON_CHAIN
            else RecoveryTarget.CHANNEL_REFUND
        )
        target_ref = "0xcontract" if channel is LedgerChannel.ON_CHAIN else channel.value
        with pytest.raises(LedgerInvariantError):
            RecoveryIntent(
                channel=channel,
                target=target,
                returns_to_custody=True,
                target_ref=target_ref,
                custody_account_id=_CUSTODY,
            )


class TestSettlementTransaction:
    async def test_entry_shares_outbox_key_inside_the_unit_of_work(self) -> None:
        sentinel = object()
        seen: dict[str, Any] = {}

        class _Outbox:
            async def enqueue(self, event: SettlementEvent, *, session: object = None) -> bool:
                seen["outbox_session"] = session
                seen["event_id"] = event.event_id
                return True

        class _Ledger:
            async def insert(self, entry: LedgerEntry, *, session: object = None) -> bool:
                seen["ledger_session"] = session
                seen["key"] = entry.idempotency_key
                seen["status"] = entry.status
                seen["channel"] = entry.channel
                seen["payment_task_id"] = entry.payment_task_id
                return True

        class _Uow:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield sentinel

        repo = AsyncMock(spec=ITaskRepository)
        task = _submitted_task()
        repo.find_by_id.return_value = task
        repo.compare_and_save.return_value = True
        pool = AsyncMock(spec=TaskPool)
        pool.record_completion = AsyncMock()
        service = TaskService(
            repository=repo,
            task_pool=pool,
            payment_manager=AsyncMock(),
            settlement_outbox=_Outbox(),  # type: ignore[arg-type]
            unit_of_work=_Uow(),  # type: ignore[arg-type]
            ledger_repository=_Ledger(),  # type: ignore[arg-type]
        )

        await service.complete_task("task-saga", "creator-1", notes="approve")

        assert seen["outbox_session"] is sentinel
        assert seen["ledger_session"] is sentinel
        assert seen["key"] == seen["event_id"]
        assert seen["status"] is LedgerEntryStatus.AWAITING_RECEIPT
        assert seen["channel"] is LedgerChannel.BACKEND_CREDITS
        assert seen["payment_task_id"] == "pay-saga-1"

    async def test_ledger_failure_does_not_run_inline_settlement(self) -> None:
        class _Boom:
            async def enqueue(self, event: SettlementEvent, *, session: object = None) -> bool:
                del event, session
                return True

        class _Ledger:
            async def insert(self, entry: LedgerEntry, *, session: object = None) -> bool:
                del entry, session
                raise RuntimeError("ledger down")

        class _Uow:
            def __init__(self) -> None:
                self.rolled_back = False

            @asynccontextmanager
            async def transaction(self) -> Any:
                try:
                    yield object()
                except Exception:
                    self.rolled_back = True
                    raise

        repo = AsyncMock(spec=ITaskRepository)
        repo.find_by_id.return_value = _submitted_task()
        repo.compare_and_save.return_value = True
        pool = AsyncMock(spec=TaskPool)
        pool.record_completion = AsyncMock()
        payment = AsyncMock()
        uow = _Uow()
        service = TaskService(
            repository=repo,
            task_pool=pool,
            payment_manager=payment,
            settlement_outbox=_Boom(),  # type: ignore[arg-type]
            unit_of_work=uow,  # type: ignore[arg-type]
            ledger_repository=_Ledger(),  # type: ignore[arg-type]
        )

        with pytest.raises(RuntimeError, match="ledger down"):
            await service.complete_task("task-saga", "creator-1")

        assert uow.rolled_back is True
        pool.record_completion.assert_not_awaited()
        payment.update_status.assert_not_awaited()

    async def test_disarmed_saga_does_not_write_the_ledger(self) -> None:
        class _Ledger:
            def __init__(self) -> None:
                self.called = False

            async def insert(self, entry: LedgerEntry, *, session: object = None) -> bool:
                del entry, session
                self.called = True
                return True

        class _Uow:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield object()

        repo = AsyncMock(spec=ITaskRepository)
        repo.find_by_id.return_value = _submitted_task()
        repo.compare_and_save.return_value = True
        pool = AsyncMock(spec=TaskPool)
        pool.record_completion = AsyncMock()
        ledger = _Ledger()
        service = TaskService(
            repository=repo,
            task_pool=pool,
            payment_manager=AsyncMock(),
            settlement_outbox=AsyncMock(),
            unit_of_work=_Uow(),  # type: ignore[arg-type]
            outbox_enqueue_required=False,
            ledger_repository=ledger,  # type: ignore[arg-type]
        )

        await service.complete_task("task-saga", "creator-1")

        assert ledger.called is False


class TestPostgresInsertShape:
    def test_insert_statement_refuses_succeeded(self) -> None:
        with pytest.raises(LedgerInvariantError):
            ledger_insert_statement(_entry(status=LedgerEntryStatus.SUCCEEDED))

    def test_insert_uses_conflict_do_nothing(self) -> None:
        statement = ledger_insert_statement(_entry())
        sql = str(statement.compile(dialect=postgresql.dialect())).upper()
        assert sql.startswith("INSERT")
        assert "ON CONFLICT" in sql
        assert "IDEMPOTENCY_KEY" in sql
        assert "DO NOTHING" in sql

    def test_timeout_update_matches_only_awaiting_receipt(self) -> None:
        entry = _entry(channel=LedgerChannel.ON_CHAIN, channel_target_ref="0xcontract")
        intent = RecoveryIntent(
            channel=LedgerChannel.ON_CHAIN,
            target=RecoveryTarget.ON_CHAIN,
            returns_to_custody=False,
            target_ref="0xcontract",
            custody_account_id=None,
        )
        statement = fail_awaiting_statement(
            idempotency_key=entry.idempotency_key,
            recovery_intent=intent,
            failed_at=_NOW,
        )
        compiled = statement.compile(dialect=postgresql.dialect())
        params = compiled.params
        assert params["status"] == LedgerEntryStatus.FAILED.value
        assert params["status_1"] == LedgerEntryStatus.AWAITING_RECEIPT.value
        assert LedgerEntryStatus.RECEIPT_UNFILLED.value not in params.values()
        assert LedgerEntryStatus.SUSPENDED.value not in params.values()
        sql = str(compiled).lower()
        assert "receipt_payload" in sql
        assert "is null" in sql
        assert "null" in sql

    async def test_outer_session_is_not_committed(self) -> None:
        session = AsyncMock()
        result = MagicMock()
        result.rowcount = 1
        session.execute = AsyncMock(return_value=result)
        repo = PostgresLedgerRepository(session_factory=MagicMock())

        inserted = await repo.insert(_entry(), session=session)

        assert inserted is True
        session.execute.assert_awaited()
        session.commit.assert_not_awaited()


_ALLOWED_LEDGER_CHANNELS = (
    "stripe",
    "paypal",
    "backend_credits",
    "on_chain",
    "alipay",
    "google_pay",
)


class TestLedgerSchema:
    def test_channel_check_lists_six_channels_and_excludes_unknown(self) -> None:
        table = LedgerEntryModel.__table__
        checks = {
            constraint.name: str(constraint.sqltext)
            for constraint in table.constraints
            if getattr(constraint, "name", None) and hasattr(constraint, "sqltext")
        }
        channel_check = checks["ck_ledger_entries_channel"]
        for name in _ALLOWED_LEDGER_CHANNELS:
            assert f"'{name}'" in channel_check
        assert "'wechat'" not in channel_check
        assert "'desk_drawer'" not in channel_check
        original = (
            Path(__file__).resolve().parents[2]
            / "alembic"
            / "versions"
            / "f8a9b0c1d2e3_add_ledger_entries.py"
        ).read_text(encoding="utf-8")
        assert "channel IN ('stripe', 'paypal', 'backend_credits', 'on_chain')" in original
        assert "'alipay'" not in original
        assert "'google_pay'" not in original
        migration = (
            Path(__file__).resolve().parents[2]
            / "alembic"
            / "versions"
            / "b1d2e3f4a5c6_expand_ledger_channel_check.py"
        ).read_text(encoding="utf-8")
        assert 'down_revision: str | None = "a0c1d2e3f4b5"' in migration
        for name in _ALLOWED_LEDGER_CHANNELS:
            assert f"'{name}'" in migration
        assert "'wechat'" not in migration
        assert "'desk_drawer'" not in migration
        assert {member.value for member in LedgerChannel} == set(_ALLOWED_LEDGER_CHANNELS)

    def test_status_check_is_on_ledger_entries_and_includes_suspended(self) -> None:
        table = LedgerEntryModel.__table__
        assert table.name == "ledger_entries"
        checks = {
            constraint.name: str(constraint.sqltext)
            for constraint in table.constraints
            if getattr(constraint, "name", None) and hasattr(constraint, "sqltext")
        }
        status_check = checks["ck_ledger_entries_status"]
        assert "suspended" in status_check
        assert "awaiting_receipt" in status_check
        migration = (
            Path(__file__).resolve().parents[2]
            / "alembic"
            / "versions"
            / "f8a9b0c1d2e3_add_ledger_entries.py"
        ).read_text(encoding="utf-8")
        assert "ck_ledger_entries_status" in migration
        assert "'suspended'" in migration

    def test_reconciliation_match_table_keeps_account_identifier_nullable(self) -> None:
        table = LedgerReconciliationEntryModel.__table__
        assert table.name == "ledger_reconciliation_entries"
        assert table.c.entry_id.nullable is False
        assert table.c.channel.nullable is False
        assert table.c.channel_reference.nullable is False
        assert table.c.matched_at.nullable is False
        assert table.c.account_identifier.nullable is True
        migration = (
            Path(__file__).resolve().parents[2]
            / "alembic"
            / "versions"
            / "a0c1d2e3f4b5_add_ledger_reconciliation_entries.py"
        ).read_text(encoding="utf-8")
        assert 'down_revision: str | None = "f8a9b0c1d2e3"' in migration


class TestNonDurableAndConfig:
    async def test_missing_postgres_refuses_the_write(self) -> None:
        repo = NonDurableLedgerRepository()
        with pytest.raises(LedgerNotDurableError):
            await repo.insert(_entry())

    def test_max_age_has_no_baked_in_duration(self) -> None:
        assert Settings.model_fields["ledger_pending_max_age_sec"].default is None
        with pytest.raises(LedgerExpiryUnconfigured):
            deadline_for_max_age(now=_NOW, max_age_sec=None)
        deadline = deadline_for_max_age(now=_NOW, max_age_sec=0.001)
        assert _NOW - deadline == timedelta(seconds=0.001)


def _submitted_task() -> Task:
    return Task(
        task_id="task-saga",
        creator_type="human",
        creator_id="creator-1",
        creator_name="Creator",
        title="Ledger settlement",
        description="writes the ledger with the outbox",
        reward="10",
        reward_currency="credits",
        max_participants=1,
        status=TaskStatus.SUBMITTED,
        assignee_id="agent-1",
        assignee_name="Solver",
        submission="did the thing",
        submitted_at=_NOW,
        payment_task_id="pay-saga-1",
        use_escrow=True,
    )
