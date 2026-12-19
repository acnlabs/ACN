"""PostgreSQL store for payment channel bindings.

Owns ``payment_channel_bindings``. Each row is one bound channel.
There is no balance column. ``channel_type`` is written through as a
string; this module does not branch on known channel names.

Deployments without ``DATABASE_URL`` must not copy this table into
Redis. This class is the authority, and only when PostgreSQL is configured.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ....core.interfaces.payment_channel_binding_repository import (
    IPaymentChannelBindingRepository,
    PaymentChannelBinding,
)
from .models import PaymentChannelBindingModel

logger = structlog.get_logger()


def _require_text(value: str, field_name: str) -> str:
    """Reject a blank string without rewriting the caller's value."""
    if not isinstance(value, str) or value.strip() == "":
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _period(value: str | None) -> str | None:
    """Keep a caller-supplied period string, or NULL. Do not invent one."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("reconciliation_period must be a string or None")
    return value


def _to_binding(row: PaymentChannelBindingModel) -> PaymentChannelBinding:
    return PaymentChannelBinding(
        id=row.id,
        channel_type=row.channel_type,
        account_identifier=row.account_identifier,
        agent_id=row.agent_id,
        reconciliation_period=row.reconciliation_period,
        status=row.status,
        created_at=row.created_at,
    )


class PostgresPaymentChannelBindingRepository(IPaymentChannelBindingRepository):
    """PostgreSQL-backed channel registration."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def register(
        self,
        *,
        channel_type: str,
        account_identifier: str,
        agent_id: str,
        reconciliation_period: str | None = None,
        status: str = "active",
    ) -> PaymentChannelBinding:
        channel_type = _require_text(channel_type, "channel_type")
        account_identifier = _require_text(account_identifier, "account_identifier")
        agent_id = _require_text(agent_id, "agent_id")
        status = _require_text(status, "status")
        stored_period = _period(reconciliation_period)
        binding_id = str(uuid4())
        created_at = datetime.now(UTC)
        row = PaymentChannelBindingModel(
            id=binding_id,
            channel_type=channel_type,
            account_identifier=account_identifier,
            agent_id=agent_id,
            reconciliation_period=stored_period,
            status=status,
            created_at=created_at,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
        logger.info(
            "payment_channel_binding_registered",
            binding_id=binding_id,
            agent_id=agent_id,
            channel_type=channel_type,
            status=status,
            has_reconciliation_period=stored_period is not None,
        )
        return PaymentChannelBinding(
            id=binding_id,
            channel_type=channel_type,
            account_identifier=account_identifier,
            agent_id=agent_id,
            reconciliation_period=stored_period,
            status=status,
            created_at=created_at,
        )

    async def list_by_agent(self, agent_id: str) -> list[PaymentChannelBinding]:
        stmt = (
            select(PaymentChannelBindingModel)
            .where(PaymentChannelBindingModel.agent_id == agent_id)
            .order_by(
                PaymentChannelBindingModel.created_at.asc(),
                PaymentChannelBindingModel.id.asc(),
            )
        )
        async with self._session_factory() as session:
            result = await session.execute(stmt)
            rows = result.scalars().all()
            return [_to_binding(row) for row in rows]

    async def get_by_id(self, binding_id: str) -> PaymentChannelBinding | None:
        async with self._session_factory() as session:
            row = await session.get(PaymentChannelBindingModel, binding_id)
            if row is None:
                return None
            return _to_binding(row)
