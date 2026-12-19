"""Payment channel binding repository (ADR-0017 Decision 14).

A binding row records that an agent has attached a payment channel.
It is a registration of an account reference, not a balance. ACN does
not hold funds in this table.

``channel_type`` is an open string. ``KNOWN_CHANNEL_TYPES`` names the
channels this codebase already talks about. Adding a channel is an
insert, not a new method and not a schema change. Implementations must
accept any non-empty ``channel_type``.

``reconciliation_period`` is whatever the caller supplies, or NULL.
Nothing in this contract interprets it as a number of days or starts a
reconciliation job.

PostgreSQL is the only authority for this table. A deployment without
``DATABASE_URL`` must not keep these rows in Redis.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

# Names already used by this codebase. Not a closed set and not a gate.
CHANNEL_TYPE_STRIPE = "stripe"
CHANNEL_TYPE_PAYPAL = "paypal"
CHANNEL_TYPE_BACKEND_CREDITS = "backend_credits"
CHANNEL_TYPE_ON_CHAIN = "on_chain"
CHANNEL_TYPE_ALIPAY = "alipay"
CHANNEL_TYPE_GOOGLE_PAY = "google_pay"

KNOWN_CHANNEL_TYPES: tuple[str, ...] = (
    CHANNEL_TYPE_STRIPE,
    CHANNEL_TYPE_PAYPAL,
    CHANNEL_TYPE_BACKEND_CREDITS,
    CHANNEL_TYPE_ON_CHAIN,
    CHANNEL_TYPE_ALIPAY,
    CHANNEL_TYPE_GOOGLE_PAY,
)

# Examples only. ``status`` is stored as a string and is not restricted
# to these two values.
CHANNEL_BINDING_STATUS_ACTIVE = "active"
CHANNEL_BINDING_STATUS_INACTIVE = "inactive"


@dataclass(frozen=True, slots=True)
class PaymentChannelBinding:
    """One registered payment-channel binding."""

    id: str
    channel_type: str
    account_identifier: str
    agent_id: str
    reconciliation_period: str | None
    status: str
    created_at: datetime


class IPaymentChannelBindingRepository(ABC):
    """Register, list, and read payment-channel bindings.

    The three methods are the whole contract. There is no per-channel
    method. ``channel_type`` is data, not a code branch.
    """

    @abstractmethod
    async def register(
        self,
        *,
        channel_type: str,
        account_identifier: str,
        agent_id: str,
        reconciliation_period: str | None = None,
        status: str = CHANNEL_BINDING_STATUS_ACTIVE,
    ) -> PaymentChannelBinding:
        """Insert one binding and return it, including its new id.

        ``channel_type`` may be any non-empty string, including values
        absent from ``KNOWN_CHANNEL_TYPES``. ``reconciliation_period``
        is stored as supplied. ``None`` stays NULL. Implementations must
        not substitute a duration.
        """

    @abstractmethod
    async def list_by_agent(self, agent_id: str) -> list[PaymentChannelBinding]:
        """Return bindings for ``agent_id``, oldest first."""

    @abstractmethod
    async def get_by_id(self, binding_id: str) -> PaymentChannelBinding | None:
        """Return the binding with this id, or None when it is absent."""
