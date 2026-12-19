"""Decision 15 ledger reconciliation.

The job is invoked directly via ``run_once(now)``. Channel periods come
from the listing passed in. Mismatches call ``WalletDisputeService.open_dispute``
and are not booked as a return to the custody account.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fakeredis import aioredis as fakeredis_async

import acn.services.ledger_reconciliation as reconciliation
from acn.core.entities.ledger_entry import (
    LedgerChannel,
    LedgerDirection,
    LedgerEntryStatus,
)
from acn.core.entities.ledger_entry import (
    LedgerEntry as DomainLedgerEntry,
)
from acn.core.interfaces.payment_channel_binding_repository import (
    CHANNEL_TYPE_ON_CHAIN,
    CHANNEL_TYPE_PAYPAL,
    CHANNEL_TYPE_STRIPE,
    IPaymentChannelBindingRepository,
    PaymentChannelBinding,
)
from acn.protocols.ap2.core import PaymentTask, PaymentTaskManager, PaymentTaskStatus
from acn.services.ledger_reconciliation import (
    AuthorityRecord,
    BackendCreditsAuthority,
    ChannelListing,
    InMemoryChannelDirectory,
    InMemoryLedgerEntryView,
    InMemoryReconciliationEntryStore,
    LedgerEntry,
    LedgerReconciliationJob,
    LedgerRepositoryEntryView,
    OnChainAuthority,
    PaymentChannelBindingDirectory,
    PayPalAuthority,
    ReconciliationEntry,
    ReconciliationRunResult,
    StripeAuthority,
)
from acn.services.wallet_dispute import (
    LedgerEntryPaymentTasks,
    LedgerRepositorySuspension,
    WalletDisputeService,
    wallet_dispute_service_for_manager,
)
from tests.services._ledger_fakes import InMemoryLedgerRepository

_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)

_LEDGER_CHANNEL = {
    CHANNEL_TYPE_STRIPE: LedgerChannel.STRIPE,
    CHANNEL_TYPE_PAYPAL: LedgerChannel.PAYPAL,
    CHANNEL_TYPE_ON_CHAIN: LedgerChannel.ON_CHAIN,
    "backend_credits": LedgerChannel.BACKEND_CREDITS,
}


class _HangLedger:
    """Rows the formal dispute path can suspend. Not a second ledger model."""

    def __init__(self, entries: list[DomainLedgerEntry]) -> None:
        self.rows = {entry.idempotency_key: entry for entry in entries}

    async def get_by_idempotency_key(
        self,
        idempotency_key: str,
        *,
        session: object | None = None,
    ) -> DomainLedgerEntry | None:
        del session
        return self.rows.get(idempotency_key)

    async def save(self, entry: DomainLedgerEntry, *, session: object | None = None) -> None:
        del session
        self.rows[entry.idempotency_key] = entry


async def _formal_disputes() -> WalletDisputeService:
    """Default test opener: ``WalletDisputeService.open_dispute``."""
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    return wallet_dispute_service_for_manager(manager)


async def _suspending_disputes(
    entry_id: str,
    channel: LedgerChannel,
) -> tuple[WalletDisputeService, PaymentTaskManager, PaymentTask, _HangLedger]:
    redis = fakeredis_async.FakeRedis(decode_responses=True)
    manager = PaymentTaskManager(redis=redis, discovery=AsyncMock())
    task = PaymentTask(
        buyer_agent="buyer-1",
        seller_agent="seller-1",
        task_description="reconcile",
        amount="10.00",
        status=PaymentTaskStatus.PAYMENT_CONFIRMED,
    )
    await manager.redis.set(f"{manager._prefix}{task.task_id}", task.model_dump_json())
    row = DomainLedgerEntry(
        idempotency_key=entry_id,
        channel=channel,
        direction=LedgerDirection.DEBIT,
        amount="10",
        status=LedgerEntryStatus.AWAITING_RECEIPT,
        payment_task_id=task.task_id,
    )
    repo = _HangLedger([row])
    service = wallet_dispute_service_for_manager(
        manager,
        suspension=LedgerRepositorySuspension(repo),  # type: ignore[arg-type]
        entry_payment_tasks=LedgerEntryPaymentTasks(repo),  # type: ignore[arg-type]
        ledger=repo,  # type: ignore[arg-type]
    )
    return service, manager, task, repo


def _listing(
    channel_type: str,
    account_identifier: str,
    period: str | timedelta,
) -> ChannelListing:
    return ChannelListing(
        channel_type=channel_type,
        account_identifier=account_identifier,
        reconciliation_period=period,
        status="active",
    )


def _entry(
    entry_id: str,
    channel_type: str,
    account_identifier: str,
    *,
    amount: str,
    reference: str | None,
    direction: str = "out",
) -> LedgerEntry:
    return LedgerEntry(
        entry_id=entry_id,
        channel_type=channel_type,
        account_identifier=account_identifier,
        amount=amount,
        direction=direction,
        channel_reference=reference,
    )


def _record(reference: str, amount: str, direction: str = "out") -> AuthorityRecord:
    return AuthorityRecord(
        channel_reference=reference,
        amount=amount,
        direction=direction,
    )


def _shown_period(period: str | timedelta) -> str:
    if isinstance(period, str):
        return period
    return f"PT{int(period.total_seconds())}S"


class _BlockingLedger:
    """Fails if reconciliation touches an account that is not due."""

    def __init__(self, inner: InMemoryLedgerEntryView, blocked_accounts: set[str]) -> None:
        self._inner = inner
        self._blocked = blocked_accounts

    async def list_entries(
        self, *, channel_type: str, account_identifier: str
    ) -> Sequence[LedgerEntry]:
        if account_identifier in self._blocked:
            raise AssertionError(f"ledger read for not-due account {account_identifier}")
        return await self._inner.list_entries(
            channel_type=channel_type,
            account_identifier=account_identifier,
        )


class _BlockingAuthority(StripeAuthority):
    def __init__(
        self,
        records_by_account: dict[str, Sequence[AuthorityRecord]],
        blocked_accounts: set[str],
    ) -> None:
        super().__init__(records_by_account)
        self._blocked = blocked_accounts

    async def list_records(self, account_identifier: str) -> Sequence[AuthorityRecord]:
        if account_identifier in self._blocked:
            raise AssertionError(f"authority read for not-due account {account_identifier}")
        return await super().list_records(account_identifier)


async def test_matched_pair_writes_reconciliation_entry() -> None:
    store = InMemoryReconciliationEntryStore()
    disputes = await _formal_disputes()
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                _entry(
                    "le-1",
                    "backend_credits",
                    "credits-acct",
                    amount="10.00",
                    reference="rcpt-1",
                )
            ]
        ),
        channels=InMemoryChannelDirectory([_listing("backend_credits", "credits-acct", "PT1H")]),
        authorities={
            "backend_credits": BackendCreditsAuthority({"credits-acct": [_record("rcpt-1", "10")]})
        },
        entries=store,
        disputes=disputes,
    )

    result = await job.run_once(_NOW)

    stored = await store.list_entries()
    assert len(stored) == 1
    row = stored[0]
    assert row.entry_id == "le-1"
    assert row.channel == "backend_credits"
    assert row.channel_reference == "rcpt-1"
    assert row.matched_at == _NOW
    assert row.account_identifier == "credits-acct"
    assert result.matched == (row,)
    assert result.flagged == ()


async def test_mismatch_opens_dispute_without_creating_a_dispute_table() -> None:
    store = InMemoryReconciliationEntryStore()
    disputes, manager, task, repo = await _suspending_disputes("le-9", LedgerChannel.STRIPE)
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [_entry("le-9", "stripe", "acct-s", amount="10", reference="ch_9")]
        ),
        channels=InMemoryChannelDirectory([_listing("stripe", "acct-s", "PT1H")]),
        authorities={"stripe": StripeAuthority({"acct-s": [_record("ch_9", "9")]})},
        entries=store,
        disputes=disputes,
    )

    result = await job.run_once(_NOW)

    assert await store.list_entries() == ()
    assert result.matched == ()
    assert len(result.flagged) == 1
    flag = result.flagged[0]
    assert flag.entry_id == "le-9"
    assert flag.channel == "stripe"
    assert flag.reason == "amount_mismatch"
    assert flag.routed == "routed"
    assert flag.returned_to_custody_account is False
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED
    dispute = saved.dispute
    assert dispute is not None
    assert dispute["kind"] == "wallet_ledger_ref"
    assert dispute["ledger_entry_ids"] == ["le-9"]
    assert "reason" not in dispute
    body = repo.rows["le-9"].wallet_dispute
    assert body is not None
    assert body["kind"] == "wallet_ledger"
    assert body["source"] == "reconciliation_mismatch"
    assert body["status"] == "open"
    assert body["channel"] == "stripe"
    assert body["reason"] == "amount_mismatch"
    assert body["suspended_entry_ids"] == ["le-9"]
    assert body["entry_suspension"] == "suspended"
    assert repo.rows["le-9"].status is LedgerEntryStatus.SUSPENDED
    text = _module_source()
    assert "RoutedDisputeOpener" not in text
    assert "__tablename__" not in text
    assert "sqlalchemy" not in text
    assert "create_table" not in text
    assert "dispute_entries" not in text
    assert "channel_registry" not in text
    assert "suspend_entry" not in text
    assert "release_entry" not in text


def _module_source() -> str:
    file_name = reconciliation.__file__
    assert file_name is not None
    return Path(file_name).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("short_period", "long_period"),
    [
        ("PT1H", "P30D"),
        (timedelta(hours=1), timedelta(days=30)),
    ],
)
async def test_period_comes_from_the_channel_row(
    short_period: str | timedelta,
    long_period: str | timedelta,
) -> None:
    earlier = _NOW - timedelta(hours=2)
    store = InMemoryReconciliationEntryStore()
    await store.add(
        ReconciliationEntry(
            entry_id="seed-short",
            channel="stripe",
            channel_reference="seed",
            matched_at=earlier,
            account_identifier="acct-short",
        )
    )
    await store.add(
        ReconciliationEntry(
            entry_id="seed-long",
            channel="stripe",
            channel_reference="seed",
            matched_at=earlier,
            account_identifier="acct-long",
        )
    )
    blocked = {"acct-long"}
    job = LedgerReconciliationJob(
        ledger=_BlockingLedger(
            InMemoryLedgerEntryView(
                [
                    _entry("le-short", "stripe", "acct-short", amount="1", reference="ref-s"),
                    _entry("le-long", "stripe", "acct-long", amount="1", reference="ref-l"),
                ]
            ),
            blocked,
        ),
        channels=InMemoryChannelDirectory(
            [
                _listing("stripe", "acct-short", short_period),
                _listing("stripe", "acct-long", long_period),
            ]
        ),
        authorities={
            "stripe": _BlockingAuthority(
                {"acct-short": [_record("ref-s", "1")]},
                blocked,
            )
        },
        entries=store,
        disputes=await _formal_disputes(),
    )

    result = await job.run_once(_NOW)

    by_account = {row.account_identifier: row for row in result.channels}
    assert by_account["acct-short"].due is True
    assert by_account["acct-short"].skip_reason is None
    assert by_account["acct-short"].reconciliation_period == _shown_period(short_period)
    assert by_account["acct-short"].status == "active"
    assert by_account["acct-long"].due is False
    assert by_account["acct-long"].skip_reason == "not_due"
    assert by_account["acct-long"].reconciliation_period == _shown_period(long_period)
    assert by_account["acct-short"].reconciliation_period != (
        by_account["acct-long"].reconciliation_period
    )

    stored = await store.list_entries()
    new_rows = [row for row in stored if row.entry_id == "le-short"]
    assert new_rows == [
        ReconciliationEntry(
            entry_id="le-short",
            channel="stripe",
            channel_reference="ref-s",
            matched_at=_NOW,
            account_identifier="acct-short",
        )
    ]
    assert all(
        row.account_identifier != "acct-long" or row.entry_id == "seed-long" for row in stored
    )


@pytest.mark.parametrize(
    "channel_type",
    [CHANNEL_TYPE_STRIPE, CHANNEL_TYPE_PAYPAL, CHANNEL_TYPE_ON_CHAIN],
)
async def test_external_mismatch_is_not_a_return_to_custody(channel_type: str) -> None:
    authority_type = {
        CHANNEL_TYPE_STRIPE: StripeAuthority,
        CHANNEL_TYPE_PAYPAL: PayPalAuthority,
        CHANNEL_TYPE_ON_CHAIN: OnChainAuthority,
    }[channel_type]
    store = InMemoryReconciliationEntryStore()
    disputes, manager, task, repo = await _suspending_disputes(
        "le-ext",
        _LEDGER_CHANNEL[channel_type],
    )
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                _entry(
                    "le-ext",
                    channel_type,
                    "acct-ext",
                    amount="25",
                    reference="ext-ref",
                )
            ]
        ),
        channels=InMemoryChannelDirectory([_listing(channel_type, "acct-ext", timedelta(days=3))]),
        authorities={channel_type: authority_type({"acct-ext": [_record("ext-ref", "20")]})},
        entries=store,
        disputes=disputes,
    )

    result = await job.run_once(_NOW)

    assert result.matched == ()
    assert await store.list_entries() == ()
    assert len(result.flagged) == 1
    flag = result.flagged[0]
    assert flag.channel == channel_type
    assert flag.reason == "amount_mismatch"
    assert flag.routed == "routed"
    assert flag.returned_to_custody_account is False
    assert "custody" not in flag.reason
    assert "托管" not in flag.reason
    assert "return_to_escrow_account" not in flag.reason
    assert "钱回托管实户" not in flag.reason
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED
    dispute = saved.dispute
    assert dispute is not None
    assert dispute["kind"] == "wallet_ledger_ref"
    assert dispute["ledger_entry_ids"] == ["le-ext"]
    body = repo.rows["le-ext"].wallet_dispute
    assert body is not None
    assert body["channel"] == channel_type
    assert body["status"] == "open"
    assert body["channel_result"] is None
    assert "return_to_escrow_account" not in body["reason"]
    assert repo.rows["le-ext"].status is LedgerEntryStatus.SUSPENDED
    assert "returned_to_custody_account" not in ReconciliationEntry.__dataclass_fields__


def test_import_does_not_schedule_or_open_a_network_client() -> None:
    text = _module_source()
    assert "create_task" not in text
    assert "while True" not in text
    for banned in ("import httpx", "import requests", "import aiohttp", "urlopen", "httpx."):
        assert banned not in text


async def _due_by_account(periods: dict[str, str]) -> dict[str, bool]:
    """Run two Stripe bindings whose periods are whatever ``periods`` says."""
    earlier = _NOW - timedelta(hours=2)
    store = InMemoryReconciliationEntryStore()
    for account in periods:
        await store.add(
            ReconciliationEntry(
                entry_id=f"seed-{account}",
                channel="stripe",
                channel_reference="seed",
                matched_at=earlier,
                account_identifier=account,
            )
        )
    blocked = {account for account, period in periods.items() if period == "P30D"}
    due_accounts = [account for account, period in periods.items() if period == "PT1H"]
    job = LedgerReconciliationJob(
        ledger=_BlockingLedger(
            InMemoryLedgerEntryView(
                [
                    _entry(f"le-{account}", "stripe", account, amount="1", reference="ref")
                    for account in due_accounts
                ]
            ),
            blocked,
        ),
        channels=InMemoryChannelDirectory(
            [_listing("stripe", account, period) for account, period in periods.items()]
        ),
        authorities={
            "stripe": _BlockingAuthority(
                {account: [_record("ref", "1")] for account in due_accounts},
                blocked,
            )
        },
        entries=store,
        disputes=await _formal_disputes(),
    )
    result: ReconciliationRunResult = await job.run_once(_NOW)
    return {row.account_identifier: row.due for row in result.channels}


async def test_swapping_periods_swaps_which_account_is_due() -> None:
    first = await _due_by_account({"acct-a": "PT1H", "acct-b": "P30D"})
    second = await _due_by_account({"acct-a": "P30D", "acct-b": "PT1H"})
    assert first == {"acct-a": True, "acct-b": False}
    assert second == {"acct-a": False, "acct-b": True}


class _BindingRepo(IPaymentChannelBindingRepository):
    """In-test stand-in. Reconciliation may list bindings and must not register them."""

    def __init__(self, rows: list[PaymentChannelBinding]) -> None:
        self._rows = rows
        self.listed_agents: list[str] = []
        self.register_calls = 0

    async def register(
        self,
        *,
        channel_type: str,
        account_identifier: str,
        agent_id: str,
        reconciliation_period: str | None = None,
        status: str = "active",
    ) -> PaymentChannelBinding:
        self.register_calls += 1
        raise AssertionError("reconciliation must not register a channel binding")

    async def list_by_agent(self, agent_id: str) -> list[PaymentChannelBinding]:
        self.listed_agents.append(agent_id)
        return [row for row in self._rows if row.agent_id == agent_id]

    async def get_by_id(self, binding_id: str) -> PaymentChannelBinding | None:
        return next((row for row in self._rows if row.id == binding_id), None)


def _binding(
    binding_id: str,
    account_identifier: str,
    period: str | None,
) -> PaymentChannelBinding:
    return PaymentChannelBinding(
        id=binding_id,
        channel_type=CHANNEL_TYPE_STRIPE,
        account_identifier=account_identifier,
        agent_id="agent-1",
        reconciliation_period=period,
        status="active",
        created_at=_NOW,
    )


async def test_period_is_read_from_the_channel_binding_repository() -> None:
    repo = _BindingRepo(
        [
            _binding("b-short", "acct-short", "PT1H"),
            _binding("b-long", "acct-long", "P30D"),
            _binding("b-null", "acct-null", None),
        ]
    )
    earlier = _NOW - timedelta(hours=2)
    store = InMemoryReconciliationEntryStore()
    for account in ("acct-short", "acct-long", "acct-null"):
        await store.add(
            ReconciliationEntry(
                entry_id=f"seed-{account}",
                channel=CHANNEL_TYPE_STRIPE,
                channel_reference="seed",
                matched_at=earlier,
                account_identifier=account,
            )
        )
    blocked = {"acct-long", "acct-null"}
    job = LedgerReconciliationJob(
        ledger=_BlockingLedger(
            InMemoryLedgerEntryView(
                [
                    _entry(
                        "le-short",
                        CHANNEL_TYPE_STRIPE,
                        "acct-short",
                        amount="1",
                        reference="ref-s",
                    )
                ]
            ),
            blocked,
        ),
        channels=PaymentChannelBindingDirectory(repo, ["agent-1"]),
        authorities={
            CHANNEL_TYPE_STRIPE: _BlockingAuthority(
                {"acct-short": [_record("ref-s", "1")]},
                blocked,
            )
        },
        entries=store,
        disputes=await _formal_disputes(),
    )

    result = await job.run_once(_NOW)

    assert repo.listed_agents == ["agent-1"]
    assert repo.register_calls == 0
    by_account = {row.account_identifier: row for row in result.channels}
    assert by_account["acct-short"].due is True
    assert by_account["acct-short"].reconciliation_period == "PT1H"
    assert by_account["acct-long"].due is False
    assert by_account["acct-long"].skip_reason == "not_due"
    assert by_account["acct-long"].reconciliation_period == "P30D"
    assert by_account["acct-null"].due is False
    assert by_account["acct-null"].skip_reason == "missing_period"
    assert by_account["acct-null"].reconciliation_period == ""
    stored = await store.list_entries()
    assert [row.entry_id for row in stored if row.entry_id == "le-short"] == ["le-short"]


async def test_unscoped_ledger_row_pairs_on_existing_columns() -> None:
    store = InMemoryReconciliationEntryStore()
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                LedgerEntry(
                    entry_id="idem-target",
                    channel_type="stripe",
                    account_identifier=None,
                    amount="10",
                    direction="out",
                    channel_target_ref="ch_target",
                    payment_task_id="pay-other",
                    idempotency_key="idem-target",
                ),
                LedgerEntry(
                    entry_id="idem-task",
                    channel_type="stripe",
                    account_identifier=None,
                    amount="4",
                    direction="out",
                    payment_task_id="pay-b",
                    idempotency_key="idem-task",
                ),
            ]
        ),
        channels=InMemoryChannelDirectory(
            [
                _listing("stripe", "acct-a", "PT1H"),
                _listing("stripe", "acct-b", "PT1H"),
            ]
        ),
        authorities={
            "stripe": StripeAuthority(
                {
                    "acct-a": [_record("ch_target", "10")],
                    "acct-b": [_record("pay-b", "4")],
                }
            )
        },
        entries=store,
        disputes=await _formal_disputes(),
    )

    result = await job.run_once(_NOW)

    by_id = {row.entry_id: row for row in result.matched}
    assert set(by_id) == {"idem-target", "idem-task"}
    assert by_id["idem-target"].channel_reference == "ch_target"
    assert by_id["idem-target"].account_identifier == "acct-a"
    assert by_id["idem-task"].channel_reference == "pay-b"
    assert by_id["idem-task"].account_identifier == "acct-b"
    assert result.flagged == ()


async def test_pairing_does_not_treat_dispute_host_as_payment_task() -> None:
    store = InMemoryReconciliationEntryStore()
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                LedgerEntry(
                    entry_id="idem-host",
                    channel_type="stripe",
                    account_identifier=None,
                    amount="10",
                    direction="out",
                    payment_task_id="ledger-dispute:idem-host",
                    idempotency_key="idem-host",
                ),
                LedgerEntry(
                    entry_id="idem-real",
                    channel_type="stripe",
                    account_identifier=None,
                    amount="4",
                    direction="out",
                    payment_task_id="pay-real",
                    idempotency_key="idem-real",
                ),
            ]
        ),
        channels=InMemoryChannelDirectory(
            [
                _listing("stripe", "acct-host", "PT1H"),
                _listing("stripe", "acct-real", "PT1H"),
            ]
        ),
        authorities={
            "stripe": StripeAuthority(
                {
                    "acct-host": [_record("ledger-dispute:idem-host", "10")],
                    "acct-real": [_record("pay-real", "4")],
                }
            )
        },
        entries=store,
        disputes=await _formal_disputes(),
    )

    result = await job.run_once(_NOW)

    matched_ids = {row.entry_id for row in result.matched}
    assert "idem-host" not in matched_ids
    assert "idem-real" in matched_ids
    flagged_ids = {flag.entry_id for flag in result.flagged}
    assert "idem-host" in flagged_ids

    repo = InMemoryLedgerRepository()
    await repo.insert(
        DomainLedgerEntry(
            idempotency_key="idem-host-view",
            channel=LedgerChannel.STRIPE,
            direction=LedgerDirection.DEBIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id="ledger-dispute:idem-host-view",
        )
    )
    rows = await LedgerRepositoryEntryView(repo).list_entries(
        channel_type="stripe",
        account_identifier="acct-host",
    )
    assert len(rows) == 1
    assert rows[0].payment_task_id is None


async def test_unmatched_unscoped_row_opens_one_formal_dispute() -> None:
    disputes, manager, task, repo = await _suspending_disputes(
        "idem-miss",
        LedgerChannel.STRIPE,
    )
    job = LedgerReconciliationJob(
        ledger=InMemoryLedgerEntryView(
            [
                LedgerEntry(
                    entry_id="idem-miss",
                    channel_type="stripe",
                    account_identifier=None,
                    amount="10",
                    direction="out",
                    idempotency_key="idem-miss",
                    channel_target_ref="nope",
                )
            ]
        ),
        channels=InMemoryChannelDirectory(
            [
                _listing("stripe", "acct-a", "PT1H"),
                _listing("stripe", "acct-b", "PT1H"),
            ]
        ),
        authorities={
            "stripe": StripeAuthority(
                {
                    "acct-a": [_record("other-a", "10")],
                    "acct-b": [_record("other-b", "10")],
                }
            )
        },
        entries=InMemoryReconciliationEntryStore(),
        disputes=disputes,
    )

    result = await job.run_once(_NOW)

    assert result.matched == ()
    assert [flag.entry_id for flag in result.flagged if flag.entry_id] == ["idem-miss"]
    assert repo.rows["idem-miss"].status is LedgerEntryStatus.SUSPENDED
    saved = await manager.get_task(task.task_id)
    assert saved is not None
    assert saved.status == PaymentTaskStatus.PAYMENT_CONFIRMED
    assert saved.dispute is not None
    assert saved.dispute["kind"] == "wallet_ledger_ref"
    assert saved.dispute["ledger_entry_ids"] == ["idem-miss"]
    body = repo.rows["idem-miss"].wallet_dispute
    assert body is not None
    assert body["suspended_entry_ids"] == ["idem-miss"]
    assert body["reason"] == "missing_on_channel"


async def test_repository_view_leaves_account_identifier_empty() -> None:
    repo = InMemoryLedgerRepository()
    await repo.insert(
        DomainLedgerEntry(
            idempotency_key="idem-view",
            channel=LedgerChannel.STRIPE,
            direction=LedgerDirection.DEBIT,
            amount="10",
            status=LedgerEntryStatus.AWAITING_RECEIPT,
            payment_task_id="pay-view",
            channel_target_ref="ref-view",
        )
    )
    view = LedgerRepositoryEntryView(repo)
    rows = await view.list_entries(channel_type="stripe", account_identifier="not-on-the-ledger")
    assert len(rows) == 1
    row = rows[0]
    assert row.account_identifier is None
    assert row.entry_id == "idem-view"
    assert row.idempotency_key == "idem-view"
    assert row.payment_task_id == "pay-view"
    assert row.channel_target_ref == "ref-view"
    assert row.channel_type == "stripe"
    assert await view.list_entries(channel_type="paypal", account_identifier="x") == ()
