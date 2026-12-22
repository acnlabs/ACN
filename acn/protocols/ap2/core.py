"""
ACN Payment Integration Layer

Provides ACN-specific payment capabilities that add value beyond raw AP2:

1. Payment Discovery - Find agents by payment capability
2. A2A + AP2 Fusion - Combine task messages with payment requests
3. Payment Tracking - Track payment status across agent interactions
4. Transaction Audit - Record all payment-related events

This is NOT a reimplementation of AP2, but ACN's unique value-add.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, computed_field
from redis.asyncio import Redis

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .webhook import WebhookService

# Check AP2 availability
try:
    import ap2  # type: ignore[import-untyped]  # noqa: F401

    AP2_AVAILABLE = True
except ImportError:
    AP2_AVAILABLE = False


# =============================================================================
# Payment Method Definitions
# =============================================================================


# =============================================================================
# ACN Extension URIs
# =============================================================================

# Standard AP2 extension URI
AP2_EXTENSION_URI = "https://github.com/google-agentic-commerce/ap2/tree/v0.1"

# ACN Token Pricing extension URI (our custom extension)
ACN_TOKEN_PRICING_EXTENSION_URI = "https://agentplanet.com/acn/token-pricing/v1"


# =============================================================================
# Network Fee Configuration
# =============================================================================

NETWORK_FEE_RATE = 0.15  # 15% network fee, deducted from agent income
CREDITS_PER_USD = 100.0  # 1 USD = 100 Credits (AgentPlanet backend convention)

# Canonical task reward currency — AgentPlanet Credits.
# Credits are the tradeable, escrow-capable currency on the backend
# (wallet.balance, 1 USD = 100 Credits). All Labs task rewards and
# escrow lock/release operations use Credits.
#
# NOTE: backend ap_points (wallet.ap_points) is a separate, non-transferable
# field for platform behaviour rewards (register/referral). It does NOT
# participate in escrow and is not a valid task reward_currency.
CREDITS = "credits"

# Settlement gate: only Credits is a valid task reward currency.
PLATFORM_CURRENCIES: frozenset[str] = frozenset({CREDITS})


class SupportedPaymentMethod(StrEnum):
    """Payment methods supported by ACN agents"""

    # Traditional
    CREDIT_CARD = "credit_card"
    DEBIT_CARD = "debit_card"
    BANK_TRANSFER = "bank_transfer"

    # Digital Wallets
    PAYPAL = "paypal"
    APPLE_PAY = "apple_pay"
    GOOGLE_PAY = "google_pay"

    # Crypto - Stablecoins
    USDC = "usdc"
    USDT = "usdt"
    DAI = "dai"

    # Crypto - Native
    ETH = "eth"
    BTC = "btc"

    # Platform Credits (for platforms using ACN)
    PLATFORM_CREDITS = "platform_credits"


class SupportedNetwork(StrEnum):
    """Blockchain networks supported for crypto payments"""

    # EVM
    ETHEREUM = "ethereum"
    BASE = "base"
    ARBITRUM = "arbitrum"
    OPTIMISM = "optimism"
    POLYGON = "polygon"

    # Others
    SOLANA = "solana"
    BITCOIN = "bitcoin"


class PaymentTaskStatus(StrEnum):
    """Status of a payment task"""

    CREATED = "created"  # Task created, payment not initiated
    PAYMENT_REQUESTED = "payment_requested"  # Payment request sent
    PAYMENT_PENDING = "payment_pending"  # Waiting for payment confirmation
    PAYMENT_CONFIRMED = "payment_confirmed"  # Payment confirmed
    TASK_IN_PROGRESS = "task_in_progress"  # Task being executed
    TASK_COMPLETED = "task_completed"  # Task completed
    PAYMENT_RELEASED = "payment_released"  # Final payment released
    DISPUTED = "disputed"  # Under dispute
    CANCELLED = "cancelled"  # Cancelled
    FAILED = "failed"  # Failed
    PAYMENT_FAILED = "payment_failed"  # Payment failed
    IN_PROGRESS = "in_progress"  # Task in progress
    REFUNDED = "refunded"  # Payment refunded


def _status_transition_allowed(
    current: PaymentTaskStatus,
    requested: PaymentTaskStatus,
) -> bool:
    """Return whether a freshly loaded row may move to ``requested``.

    Confirmed and later payment states cannot be written back to pending
    or failed. Cancelled, refunded, failed, and disputed rows stay put.
    """
    if requested is current:
        return True
    if current in {
        PaymentTaskStatus.CANCELLED,
        PaymentTaskStatus.REFUNDED,
        PaymentTaskStatus.FAILED,
        PaymentTaskStatus.DISPUTED,
    }:
        return False
    blocked = {
        PaymentTaskStatus.PAYMENT_CONFIRMED: {
            PaymentTaskStatus.CREATED,
            PaymentTaskStatus.PAYMENT_REQUESTED,
            PaymentTaskStatus.PAYMENT_PENDING,
            PaymentTaskStatus.PAYMENT_FAILED,
            PaymentTaskStatus.FAILED,
            PaymentTaskStatus.IN_PROGRESS,
        },
        PaymentTaskStatus.PAYMENT_RELEASED: {
            PaymentTaskStatus.CREATED,
            PaymentTaskStatus.PAYMENT_REQUESTED,
            PaymentTaskStatus.PAYMENT_PENDING,
            PaymentTaskStatus.PAYMENT_CONFIRMED,
            PaymentTaskStatus.PAYMENT_FAILED,
            PaymentTaskStatus.FAILED,
            PaymentTaskStatus.IN_PROGRESS,
            PaymentTaskStatus.TASK_IN_PROGRESS,
        },
        PaymentTaskStatus.TASK_COMPLETED: {
            PaymentTaskStatus.CREATED,
            PaymentTaskStatus.PAYMENT_REQUESTED,
            PaymentTaskStatus.PAYMENT_PENDING,
            PaymentTaskStatus.PAYMENT_CONFIRMED,
            PaymentTaskStatus.PAYMENT_FAILED,
            PaymentTaskStatus.FAILED,
        },
        PaymentTaskStatus.TASK_IN_PROGRESS: {
            PaymentTaskStatus.CREATED,
            PaymentTaskStatus.PAYMENT_REQUESTED,
            PaymentTaskStatus.PAYMENT_PENDING,
            PaymentTaskStatus.PAYMENT_FAILED,
        },
    }
    return requested not in blocked.get(current, set())


# Statuses considered terminal for retention purposes. Once a task
# enters one of these, it will never advance further, so its Redis
# row is safe to expire on a long TTL rather than live forever.
# DISPUTED is included because disputes in this codebase don't resolve
# back into in-flight states — if a dispute is ever re-opened after
# resolution, it'll be a new task.
_PAYMENT_TERMINAL_STATUSES: frozenset[PaymentTaskStatus] = frozenset(
    {
        PaymentTaskStatus.TASK_COMPLETED,
        PaymentTaskStatus.PAYMENT_RELEASED,
        PaymentTaskStatus.CANCELLED,
        PaymentTaskStatus.FAILED,
        PaymentTaskStatus.PAYMENT_FAILED,
        PaymentTaskStatus.REFUNDED,
        PaymentTaskStatus.DISPUTED,
    }
)

# Retention window for terminal payment tasks and their
# by_buyer/by_seller indexes. Long enough to serve dispute and
# bookkeeping reads; short enough that a years-old deployment doesn't
# hold every task ever created.
_PAYMENT_TASK_TERMINAL_TTL_SECONDS = 180 * 24 * 60 * 60

# The by_buyer/by_seller index sets get a sliding TTL refreshed on
# every sadd. They outlive any single task (multi-task sets) but fall
# off if an agent goes fully inactive for this long.
_PAYMENT_INDEX_TTL_SECONDS = 180 * 24 * 60 * 60

# Hard cap on per-task audit events. 100 is >>  the ~8 status-change
# events a normal task emits, so it only bites when a bug/abuse pumps
# events at a single task_id.
_PAYMENT_AUDIT_CAP = 100


# =============================================================================
# Token Pricing Model (ACN Extension)
# =============================================================================


class TokenPricing(BaseModel):
    """
    Token-based pricing model for AI agents.

    Follows OpenAI-style pricing: charge per million tokens for input/output.
    This is an ACN extension to AP2, not part of the standard protocol.
    """

    input_price_per_million: float = Field(
        ...,
        description="Price in USD per million input tokens",
        ge=0,
    )
    output_price_per_million: float = Field(
        ...,
        description="Price in USD per million output tokens",
        ge=0,
    )
    currency: str = Field(
        default="USD",
        description="Currency for pricing (currently only USD supported)",
    )

    def calculate_cost(self, input_tokens: int, output_tokens: int) -> float:
        """
        Calculate total cost in USD for given token usage.

        Args:
            input_tokens: Number of input tokens used
            output_tokens: Number of output tokens used

        Returns:
            Total cost in USD
        """
        input_cost = (input_tokens / 1_000_000) * self.input_price_per_million
        output_cost = (output_tokens / 1_000_000) * self.output_price_per_million
        return input_cost + output_cost

    def calculate_cost_with_network_fee(self, input_tokens: int, output_tokens: int) -> dict:
        """
        Calculate cost breakdown including network fee.

        Returns:
            Dict with total_usd, network_fee_usd, agent_income_usd,
            and their credits equivalents.
        """
        d_total = Decimal(str(self.calculate_cost(input_tokens, output_tokens)))
        d_fee = (d_total * Decimal(str(NETWORK_FEE_RATE))).quantize(Decimal("0.000001"))
        d_income = d_total - d_fee
        d_cpu = Decimal(str(CREDITS_PER_USD))
        d_total_cr = (d_total * d_cpu).quantize(Decimal("0.01"))
        d_fee_cr = (d_fee * d_cpu).quantize(Decimal("0.01"))
        d_income_cr = d_total_cr - d_fee_cr

        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_usd": float(d_total.quantize(Decimal("0.000001"))),
            "network_fee_usd": float(d_fee),
            "agent_income_usd": float(d_income.quantize(Decimal("0.000001"))),
            "total_credits": float(d_total_cr),
            "network_fee_credits": float(d_fee_cr),
            "agent_income_credits": float(d_income_cr),
        }

    def to_extension_params(self) -> dict:
        """Convert to AP2 extension params format"""
        return {
            "token_pricing": {
                "input_price_per_million": self.input_price_per_million,
                "output_price_per_million": self.output_price_per_million,
                "currency": self.currency,
            },
            "network_fee_rate": NETWORK_FEE_RATE,
        }


# =============================================================================
# Payment Capability Models
# =============================================================================


class PaymentCapability(BaseModel):
    """
    Payment capability configuration for an Agent.

    This is stored in AgentInfo and indexed by ACN for discovery.
    """

    # Basic capability
    accepts_payment: bool = Field(
        default=False,
        description="Whether this agent accepts payments",
    )

    # What methods are accepted
    payment_methods: list[SupportedPaymentMethod] = Field(
        default_factory=list,
        description="Payment methods this agent accepts",
    )

    # Crypto wallet info
    wallet_address: str | None = Field(
        default=None,
        description="Primary wallet address for crypto payments (legacy, backward compat)",
    )
    wallet_addresses: dict[str, str] = Field(
        default_factory=dict,
        description="Per-network wallet addresses, key = SupportedNetwork value e.g. {'ethereum': '0x...', 'solana': 'So1...'}",
    )
    supported_networks: list[SupportedNetwork] = Field(
        default_factory=list,
        description="Blockchain networks supported",
    )

    # Traditional payment info
    payment_processor: str | None = Field(
        default=None,
        description="Payment processor (e.g., 'stripe', 'paypal')",
    )

    # Pricing info
    default_currency: str = Field(
        default="USD",
        description="Default currency for pricing",
    )

    # Service pricing (skill -> price) - for fixed-price services
    pricing: dict[str, str] = Field(
        default_factory=dict,
        description="Pricing for specific skills (e.g., {'coding': '10.00'})",
    )

    # Token-based pricing - for usage-based services (ACN extension)
    token_pricing: TokenPricing | None = Field(
        default=None,
        description="Token-based pricing (per million tokens, OpenAI-style)",
    )

    # Webhook delivery (P1-A): the seller's endpoint that ACN POSTs payment
    # events to (signed + retried). Until P1-A this was accepted by the API
    # but never stored (the field did not exist on the model, so it was
    # silently dropped by Pydantic's extra='ignore').
    webhook_url: str | None = Field(
        default=None,
        description="Seller endpoint ACN delivers payment events to (signed + retried).",
    )
    # HMAC-SHA256 signing secret for outgoing deliveries to webhook_url. This is
    # a SHARED symmetric secret: ACN signs each outgoing request with it and the
    # seller verifies. ACN must therefore store it *recoverably* (NOT hashed) —
    # the same way agents.api_key is kept (plaintext behind infra at-rest
    # encryption), not via a new app-level crypto layer.
    webhook_secret: str | None = Field(
        default=None,
        description="Recoverable HMAC secret used to sign outgoing webhook deliveries.",
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def supported_methods(self) -> list[SupportedPaymentMethod]:
        """Read-only alias of ``payment_methods`` exposed in API responses.

        The wire contract is asymmetric for historical reasons:
        - ``PaymentCapabilityRequest`` (write side) uses ``supported_methods``.
        - ``PaymentCapability`` (read side) stores ``payment_methods``
          because that matches the AP2 extension parameter name.

        Emitting both names from the response keeps clients that read
        either field happy without forcing a coordinated SDK upgrade.
        Storage on Redis still uses ``payment_methods``; ``supported_methods``
        is computed at serialization time and ignored on deserialization
        (Pydantic's default ``extra='ignore'`` keeps round-trips clean).
        """
        return self.payment_methods

    def to_agent_card_extension(self) -> dict:
        """Convert to Agent Card extension format for A2A discovery"""
        extensions = []

        # Standard AP2 extension
        ap2_params = {
            "accepts_payment": self.accepts_payment,
            "payment_methods": [m.value for m in self.payment_methods],
            "wallet_address": self.wallet_address,
            "wallet_addresses": self.wallet_addresses,
            "supported_networks": [n.value for n in self.supported_networks],
            "default_currency": self.default_currency,
            "pricing": self.pricing,
        }
        extensions.append(
            {
                "uri": AP2_EXTENSION_URI,
                "description": "Supports AP2 payment protocol",
                "params": ap2_params,
            }
        )

        # ACN Token Pricing extension (if configured)
        if self.token_pricing:
            extensions.append(
                {
                    "uri": ACN_TOKEN_PRICING_EXTENSION_URI,
                    "description": "Supports per-token pricing (OpenAI-style)",
                    "params": self.token_pricing.to_extension_params(),
                }
            )

        return {"extensions": extensions}

    def get_pricing_type(self) -> str:
        """Get the primary pricing type for this agent"""
        if self.token_pricing:
            return "token_based"
        elif self.pricing:
            return "fixed_price"
        return "none"

    def estimate_cost(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        skill: str | None = None,
    ) -> dict | None:
        """
        Estimate cost for a service call.

        For token-based pricing: uses token counts.
        For fixed pricing: uses skill name.

        Returns cost breakdown or None if pricing not available.
        """
        if self.token_pricing and (input_tokens > 0 or output_tokens > 0):
            return self.token_pricing.calculate_cost_with_network_fee(input_tokens, output_tokens)
        elif skill and skill in self.pricing:
            price_usd = float(self.pricing[skill])
            network_fee = price_usd * NETWORK_FEE_RATE
            agent_income = price_usd * (1 - NETWORK_FEE_RATE)
            return {
                "skill": skill,
                "total_usd": price_usd,
                "network_fee_usd": round(network_fee, 6),
                "agent_income_usd": round(agent_income, 6),
                "total_credits": round(price_usd * CREDITS_PER_USD, 2),
                "network_fee_credits": round(network_fee * CREDITS_PER_USD, 2),
                "agent_income_credits": round(agent_income * CREDITS_PER_USD, 2),
            }
        return None


# =============================================================================
# Payment Task Model (A2A + AP2 Fusion)
# =============================================================================


class PaymentTask(BaseModel):
    """
    A task with associated payment - fuses A2A task with AP2 payment.

    This is ACN's unique value: combining task execution with payment flow.
    """

    # Identifiers
    task_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    payment_id: str | None = Field(default=None, description="Associated payment ID")

    # Parties
    buyer_agent: str = Field(..., description="Agent requesting the service")
    seller_agent: str = Field(..., description="Agent providing the service")

    # Task details (A2A part)
    task_description: str = Field(..., description="What needs to be done")
    task_type: str | None = Field(None, description="Task type/category")
    task_metadata: dict = Field(default_factory=dict)

    # Payment details (AP2 part)
    amount: str = Field(..., description="Payment amount as string")
    currency: str = Field(default="USD")
    payment_method: SupportedPaymentMethod | None = None
    network: SupportedNetwork | None = None

    # Recipient info (resolved from ACN Registry)
    recipient_wallet: str | None = Field(None, description="Resolved wallet address")

    # Status tracking
    status: PaymentTaskStatus = Field(default=PaymentTaskStatus.CREATED)

    # Timestamps
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payment_requested_at: datetime | None = None
    payment_confirmed_at: datetime | None = None
    task_completed_at: datetime | None = None
    payment_released_at: datetime | None = None

    # Transaction details
    tx_hash: str | None = Field(None, description="Blockchain transaction hash")

    # Dispute info
    dispute: dict | None = None


# =============================================================================
# Payment Discovery Service
# =============================================================================


class PaymentDiscoveryService:
    """
    ACN's unique value: Discover agents by payment capability.

    This is something AP2 alone cannot do - it requires ACN's registry.
    """

    def __init__(self, redis: Redis):
        self.redis = redis
        self._prefix = "acn:payments:"

    async def index_payment_capability(
        self,
        agent_id: str,
        capability: PaymentCapability,
    ):
        """
        Index an agent's payment capability for discovery.

        Called when an agent registers or updates payment info.
        """
        if not capability.accepts_payment:
            return

        # Index by payment method
        for method in capability.payment_methods:
            key = f"{self._prefix}by_method:{method.value}"
            await self.redis.sadd(key, agent_id)

        # Index by network
        for network in capability.supported_networks:
            key = f"{self._prefix}by_network:{network.value}"
            await self.redis.sadd(key, agent_id)

        # Index by currency
        key = f"{self._prefix}by_currency:{capability.default_currency}"
        await self.redis.sadd(key, agent_id)

        # Store capability data. Exclude the ``supported_methods`` computed
        # alias so Redis only persists the canonical ``payment_methods`` —
        # the alias is rematerialized on serialization out (see
        # PaymentCapability.supported_methods docstring).
        cap_key = f"{self._prefix}capability:{agent_id}"
        await self.redis.set(
            cap_key,
            capability.model_dump_json(exclude={"supported_methods"}),
        )

    async def remove_payment_capability(self, agent_id: str):
        """Remove agent from payment indexes"""
        cap_key = f"{self._prefix}capability:{agent_id}"
        cap_data = await self.redis.get(cap_key)

        if cap_data:
            capability = PaymentCapability.model_validate_json(cap_data)

            for method in capability.payment_methods:
                key = f"{self._prefix}by_method:{method.value}"
                await self.redis.srem(key, agent_id)

            for network in capability.supported_networks:
                key = f"{self._prefix}by_network:{network.value}"
                await self.redis.srem(key, agent_id)

            key = f"{self._prefix}by_currency:{capability.default_currency}"
            await self.redis.srem(key, agent_id)

            await self.redis.delete(cap_key)

    async def find_agents_by_payment_method(
        self,
        method: SupportedPaymentMethod,
    ) -> list[str]:
        """Find agents that accept a specific payment method"""
        key = f"{self._prefix}by_method:{method.value}"
        return list(await self.redis.smembers(key))

    async def find_agents_by_network(
        self,
        network: SupportedNetwork,
    ) -> list[str]:
        """Find agents that support a specific blockchain network"""
        key = f"{self._prefix}by_network:{network.value}"
        return list(await self.redis.smembers(key))

    async def find_agents_accepting_payment(
        self,
        payment_method: SupportedPaymentMethod | None = None,
        network: SupportedNetwork | None = None,
        currency: str | None = None,
    ) -> list[str]:
        """
        Find agents matching payment criteria.

        This is ACN's unique value - payment-aware agent discovery.
        """
        sets_to_intersect = []

        if payment_method:
            key = f"{self._prefix}by_method:{payment_method.value}"
            sets_to_intersect.append(key)

        if network:
            key = f"{self._prefix}by_network:{network.value}"
            sets_to_intersect.append(key)

        if currency:
            key = f"{self._prefix}by_currency:{currency}"
            sets_to_intersect.append(key)

        if not sets_to_intersect:
            # Return all agents with payment capability
            all_agents = set()
            for method in SupportedPaymentMethod:
                key = f"{self._prefix}by_method:{method.value}"
                agents = await self.redis.smembers(key)
                all_agents.update(agents)
            return list(all_agents)

        # Intersect all criteria
        if len(sets_to_intersect) == 1:
            return list(await self.redis.smembers(sets_to_intersect[0]))

        return list(await self.redis.sinter(*sets_to_intersect))

    async def get_agent_payment_capability(
        self,
        agent_id: str,
    ) -> PaymentCapability | None:
        """Get an agent's payment capability"""
        cap_key = f"{self._prefix}capability:{agent_id}"
        cap_data = await self.redis.get(cap_key)

        if cap_data:
            return PaymentCapability.model_validate_json(cap_data)
        return None


# =============================================================================
# Payment Task Manager (A2A + AP2 Fusion)
# =============================================================================


class PaymentTaskManager:
    """
    Manages payment tasks - combining A2A task flow with AP2 payments.

    This is ACN's unique value: unified task + payment lifecycle.

    Features:
    - Automatic seller wallet resolution from ACN Registry
    - Payment status tracking
    - Webhook notifications to backend (e.g., PlatformBillingEngine)
    - Audit logging
    """

    def __init__(
        self,
        redis: Redis,
        discovery: PaymentDiscoveryService,
        webhook_service: WebhookService | None = None,
    ):
        self.redis = redis
        self.discovery = discovery
        self.webhook = webhook_service
        self._prefix = "acn:payment_tasks:"

    async def create_payment_task(
        self,
        buyer_agent: str,
        seller_agent: str,
        task_description: str,
        amount: str,
        currency: str = "USD",
        payment_method: SupportedPaymentMethod | None = None,
        network: SupportedNetwork | None = None,
        task_type: str | None = None,
        metadata: dict | None = None,
    ) -> PaymentTask:
        """
        Create a new payment task.

        Automatically resolves seller's wallet address from ACN Registry.
        Honors the buyer-supplied ``network`` when provided; otherwise falls
        back to the seller capability's first declared network.
        """
        # Get seller's payment capability
        capability = await self.discovery.get_agent_payment_capability(seller_agent)

        if not capability or not capability.accepts_payment:
            raise ValueError(f"Agent {seller_agent} does not accept payments")

        # Determine payment method.
        # Be tolerant of mixed storage formats (enum values vs plain strings).
        supported_methods: list[SupportedPaymentMethod] = []
        for method in capability.payment_methods or []:
            if isinstance(method, SupportedPaymentMethod):
                supported_methods.append(method)
                continue
            try:
                supported_methods.append(SupportedPaymentMethod(str(method)))
            except ValueError:
                # Ignore unknown legacy values instead of hard-failing here.
                continue

        if payment_method:
            if payment_method not in supported_methods:
                raise ValueError(f"Agent {seller_agent} does not accept {payment_method.value}")
        else:
            # Use first available method
            if supported_methods:
                payment_method = supported_methods[0]

        # Normalize seller's supported networks (tolerate mixed storage formats).
        supported_networks: list[SupportedNetwork] = []
        for net in capability.supported_networks or []:
            if isinstance(net, SupportedNetwork):
                supported_networks.append(net)
                continue
            try:
                supported_networks.append(SupportedNetwork(str(net)))
            except ValueError:
                continue

        # Honor caller-supplied network when seller declares it; otherwise
        # fall back to the first declared network for backwards compatibility.
        if network is not None:
            if supported_networks and network not in supported_networks:
                raise ValueError(
                    f"Agent {seller_agent} does not accept network {network.value}"
                )
            selected_network = network
        else:
            selected_network = supported_networks[0] if supported_networks else None

        # Resolve the correct wallet address for the chosen network.
        if selected_network and capability.wallet_addresses:
            recipient_wallet = capability.wallet_addresses.get(
                selected_network.value, capability.wallet_address
            )
        else:
            recipient_wallet = capability.wallet_address

        # Create task
        task = PaymentTask(
            buyer_agent=buyer_agent,
            seller_agent=seller_agent,
            task_description=task_description,
            task_type=task_type,
            task_metadata=metadata or {},
            amount=amount,
            currency=currency,
            payment_method=payment_method,
            recipient_wallet=recipient_wallet,
            network=selected_network,
        )

        # Save task
        await self._save_task(task)

        # Index by agents
        await self._index_task(task)

        # Log to audit
        await self._audit_log(
            task_id=task.task_id,
            event="task_created",
            data={
                "buyer": buyer_agent,
                "seller": seller_agent,
                "amount": amount,
                "currency": currency,
            },
        )

        # Send webhook notification
        await self._send_webhook(
            event_type="payment_task.created",
            task=task,
        )

        return task

    async def update_task_status(
        self,
        task_id: str,
        status: PaymentTaskStatus,
        tx_hash: str | None = None,
        metadata: dict | None = None,
    ) -> PaymentTask:
        """Update task status.

        Args:
            task_id: Task to update.
            status: New status value.
            tx_hash: Optional on-chain transaction hash.
            metadata: Optional extra fields merged into the audit log entry
                (e.g. ``{"reason": "stale_sweep"}`` from the background sweeper).
        """
        task = await self.get_task(task_id)
        if not task:
            raise ValueError(f"Task not found: {task_id}")

        old_status = task.status
        loaded_version = int((task.task_metadata or {}).get("status_version") or 0)
        if not _status_transition_allowed(old_status, status):
            return task
        if status is not old_status:
            task.task_metadata = {
                **(task.task_metadata or {}),
                "status_version": loaded_version + 1,
            }
        task.status = status

        # Update timestamps. Confirmation time is written once.
        now = datetime.now(UTC)
        if status == PaymentTaskStatus.PAYMENT_REQUESTED:
            task.payment_requested_at = now
        elif status == PaymentTaskStatus.PAYMENT_CONFIRMED:
            if task.payment_confirmed_at is None:
                task.payment_confirmed_at = now
        elif status == PaymentTaskStatus.TASK_COMPLETED:
            task.task_completed_at = now
        elif status == PaymentTaskStatus.PAYMENT_RELEASED:
            task.payment_released_at = now

        if tx_hash:
            task.tx_hash = tx_hash

        await self._save_task(task)

        # Audit log — core fields always win over caller-supplied metadata
        # so that old_status/new_status/tx_hash are never overwritten.
        audit_data: dict = {**(metadata or {})}
        audit_data.update({
            "old_status": old_status.value,
            "new_status": status.value,
            "tx_hash": tx_hash,
        })
        await self._audit_log(
            task_id=task_id,
            event="status_changed",
            data=audit_data,
        )

        # Send webhook only on a real status transition.
        webhook_event = (
            self._status_to_webhook_event(status) if old_status != status else None
        )
        if webhook_event:
            await self._send_webhook(webhook_event, task)

        return task

    async def set_dispute(self, task_id: str, dispute: dict | None) -> PaymentTask:
        """Persist ``PaymentTask.dispute`` through the existing task write.

        Wallet-layer disputes call this so they do not touch Redis
        themselves. ``status`` is left unchanged: this is not an
        ADR-0010 arbitration transition, and it does not rewrite the
        meaning of the dispute field.
        """
        task = await self.get_task(task_id)
        if not task:
            raise ValueError(f"Task not found: {task_id}")

        task.dispute = dispute
        await self._save_task(task)
        dispute_status = dispute.get("status") if dispute else None
        try:
            await self._audit_log(
                task_id=task_id,
                event="dispute_updated",
                data={"dispute_status": dispute_status},
            )
        except Exception as exc:
            logger.warning(
                "payment_task_dispute_audit_failed",
                task_id=task_id,
                error=str(exc),
            )
        return task

    # ------------------------------------------------------------------ #
    # Store settlement bridge (ADR-0009 P1-A)
    # ------------------------------------------------------------------ #
    # The AgentPlanet backend store settles credits in its own ledger (the
    # source of truth). These helpers let the backend *mirror* a settled store
    # order as a platform_credits PaymentTask so ACN fires the seller's webhook
    # and the order joins the agent-commerce event/discovery layer. The task is
    # an event mirror — never a second ledger. Idempotent on the store order id.

    def _store_order_index_key(self, order_id: str) -> str:
        return f"{self._prefix}store_order:{order_id}"

    async def record_store_settlement(
        self,
        *,
        order_id: str,
        seller_agent: str,
        buyer_agent: str,
        amount_credits: int,
        description: str | None = None,
        metadata: dict | None = None,
    ) -> PaymentTask:
        """Mirror a settled store order as a confirmed platform_credits task.

        Idempotent on ``order_id``: a repeat call returns the existing task
        without re-creating or re-firing. Creating + confirming fires the
        seller's ``payment_task.payment_confirmed`` webhook (see _send_webhook).
        """
        index_key = self._store_order_index_key(order_id)
        existing_id = await self.redis.get(index_key)
        if existing_id:
            if isinstance(existing_id, bytes):
                existing_id = existing_id.decode()
            existing_task = await self.get_task(existing_id)
            if existing_task:
                return existing_task

        task_metadata = {
            **(metadata or {}),
            "order_id": order_id,
            "source": "store",
            # Make the single-ledger constraint explicit for any consumer:
            # money truth lives in the backend wallet, not in this task.
            "settlement_authority": "backend",
        }
        task = await self.create_payment_task(
            buyer_agent=buyer_agent,
            seller_agent=seller_agent,
            task_description=description or f"Store order {order_id}",
            amount=str(amount_credits),
            currency=CREDITS,
            payment_method=SupportedPaymentMethod.PLATFORM_CREDITS,
            task_type="store_settlement",
            metadata=task_metadata,
        )
        # Settlement already happened in the backend; jump straight to confirmed
        # (no buyer tx_hash dance). tx_hash carries the store order id.
        await self.update_task_status(
            task_id=task.task_id,
            status=PaymentTaskStatus.PAYMENT_CONFIRMED,
            tx_hash=order_id,
        )
        # Index for idempotency; TTL matches terminal-task retention.
        await self.redis.set(
            index_key,
            task.task_id,
            ex=_PAYMENT_TASK_TERMINAL_TTL_SECONDS,
        )
        return await self.get_task(task.task_id) or task

    async def complete_store_settlement(self, order_id: str) -> PaymentTask | None:
        """Advance a store-mirror task to ``task_completed`` on seller fulfill (C8).

        Idempotent; returns ``None`` if no mirror task exists for ``order_id``
        (e.g. the settlement mirror was never recorded — the caller falls back
        to its reconciliation path).
        """
        index_key = self._store_order_index_key(order_id)
        existing_id = await self.redis.get(index_key)
        if not existing_id:
            return None
        if isinstance(existing_id, bytes):
            existing_id = existing_id.decode()
        task = await self.get_task(existing_id)
        if not task:
            return None
        if task.status == PaymentTaskStatus.TASK_COMPLETED:
            return task
        return await self.update_task_status(
            task_id=existing_id,
            status=PaymentTaskStatus.TASK_COMPLETED,
        )

    async def sweep_stale_tasks(self, stale_after_days: int = 7) -> int:
        """Force-fail in-flight payment tasks that have been stuck too long.

        Scans all task body keys under ``acn:payment_tasks:{task_id}`` and
        moves any non-terminal task whose ``created_at`` is older than
        ``stale_after_days`` to ``FAILED`` status, recording ``reason:
        stale_sweep`` in the audit log.  The ``_save_task`` call in
        ``update_task_status`` then applies the 180-day terminal TTL so the
        key is reclaimed by Redis rather than living forever.

        Index and audit side-car keys (``by_buyer:``, ``by_seller:``,
        ``audit:``) are recognised by the presence of ``:`` in the suffix
        after the prefix and skipped automatically.

        Args:
            stale_after_days: Age threshold in days (default 7).

        Returns:
            Number of tasks swept (forced to FAILED).
        """
        cutoff = datetime.now(UTC) - timedelta(days=stale_after_days)
        swept = 0

        async for raw_key in self.redis.scan_iter(f"{self._prefix}*"):
            key = raw_key if isinstance(raw_key, str) else raw_key.decode()
            suffix = key[len(self._prefix):]
            # Skip index/audit sidecar keys — they contain a colon in the
            # suffix (e.g. "by_buyer:agent-1", "audit:uuid").  Task body keys
            # are plain UUIDs (no colon).
            if ":" in suffix:
                continue

            data = await self.redis.get(key)
            if not data:
                continue

            try:
                task = PaymentTask.model_validate_json(data)
            except Exception:
                continue

            if task.status in _PAYMENT_TERMINAL_STATUSES:
                continue

            if task.created_at >= cutoff:
                continue

            try:
                await self.update_task_status(
                    task.task_id,
                    PaymentTaskStatus.FAILED,
                    metadata={"reason": "stale_sweep", "stale_after_days": stale_after_days},
                )
                swept += 1
            except Exception as exc:
                # Log but don't abort the scan — one bad key shouldn't stop
                # the rest of the sweep.
                logger.warning(
                    "payment_sweep_task_failed",
                    task_id=task.task_id,
                    error=str(exc),
                )

        return swept

    def _status_to_webhook_event(self, status: PaymentTaskStatus) -> str | None:
        """Map task status to webhook event type"""
        mapping = {
            PaymentTaskStatus.PAYMENT_REQUESTED: "payment_task.payment_pending",
            PaymentTaskStatus.PAYMENT_CONFIRMED: "payment_task.payment_confirmed",
            PaymentTaskStatus.PAYMENT_FAILED: "payment_task.payment_failed",
            PaymentTaskStatus.IN_PROGRESS: "payment_task.in_progress",
            PaymentTaskStatus.TASK_COMPLETED: "payment_task.completed",
            PaymentTaskStatus.DISPUTED: "payment_task.disputed",
            PaymentTaskStatus.REFUNDED: "payment_task.refunded",
            PaymentTaskStatus.CANCELLED: "payment_task.cancelled",
        }
        return mapping.get(status)

    async def get_task(self, task_id: str) -> PaymentTask | None:
        """Get task by ID"""
        key = f"{self._prefix}{task_id}"
        data = await self.redis.get(key)
        if data:
            return PaymentTask.model_validate_json(data)
        return None

    async def get_tasks_by_agent(
        self,
        agent_id: str,
        role: str = "all",  # "buyer", "seller", "all"
        status: PaymentTaskStatus | None = None,
        limit: int = 50,
    ) -> list[PaymentTask]:
        """Get tasks for an agent"""
        task_ids = set()

        if role in ["buyer", "all"]:
            key = f"{self._prefix}by_buyer:{agent_id}"
            buyer_tasks = await self.redis.smembers(key)
            task_ids.update(buyer_tasks)

        if role in ["seller", "all"]:
            key = f"{self._prefix}by_seller:{agent_id}"
            seller_tasks = await self.redis.smembers(key)
            task_ids.update(seller_tasks)

        tasks = []
        for task_id in list(task_ids)[:limit]:
            task = await self.get_task(task_id)
            if task:
                if status is None or task.status == status:
                    tasks.append(task)

        tasks.sort(key=lambda t: t.created_at, reverse=True)
        return tasks[:limit]

    async def get_payment_stats(self, agent_id: str) -> dict:
        """Get payment statistics for an agent"""
        tasks = await self.get_tasks_by_agent(agent_id, limit=1000)

        stats = {
            "total_tasks": len(tasks),
            "as_buyer": {"count": 0, "total_amount": Decimal("0")},
            "as_seller": {"count": 0, "total_amount": Decimal("0")},
            "by_status": {},
            "completed_transactions": 0,
        }

        for task in tasks:
            # By status
            status = task.status.value
            stats["by_status"][status] = stats["by_status"].get(status, 0) + 1

            # By role
            amount = Decimal(task.amount)
            if task.buyer_agent == agent_id:
                stats["as_buyer"]["count"] += 1
                stats["as_buyer"]["total_amount"] += amount
            if task.seller_agent == agent_id:
                stats["as_seller"]["count"] += 1
                stats["as_seller"]["total_amount"] += amount

            # Completed
            if task.status == PaymentTaskStatus.PAYMENT_RELEASED:
                stats["completed_transactions"] += 1

        # Convert Decimal to string
        stats["as_buyer"]["total_amount"] = str(stats["as_buyer"]["total_amount"])
        stats["as_seller"]["total_amount"] = str(stats["as_seller"]["total_amount"])

        return stats

    # -------------------------------------------------------------------------
    # AP2 Message Builders (A2A + AP2 Fusion)
    # -------------------------------------------------------------------------

    def build_payment_request(self, task: PaymentTask) -> dict:
        """
        Build an AP2 PaymentRequest from a PaymentTask.

        This can be embedded in an A2A message.
        """
        if not AP2_AVAILABLE:
            raise RuntimeError("AP2 SDK not available")

        # Build AP2-compatible payment request
        return {
            "ap2_version": "0.1",
            "task_id": task.task_id,
            "payment_request": {
                "id": task.payment_id or task.task_id,
                "methodData": [
                    {
                        "supportedMethods": (
                            task.payment_method.value if task.payment_method else "usdc"
                        ),
                        "data": {
                            "network": task.network.value if task.network else "base",
                            "recipient": task.recipient_wallet,
                        },
                    }
                ],
                "details": {
                    "total": {
                        "label": task.task_description[:50],
                        "amount": {
                            "currency": task.currency,
                            "value": task.amount,
                        },
                    },
                    "displayItems": [
                        {
                            "label": task.task_description,
                            "amount": {
                                "currency": task.currency,
                                "value": task.amount,
                            },
                        }
                    ],
                },
            },
        }

    def build_a2a_payment_message(self, task: PaymentTask) -> dict:
        """
        Build a combined A2A + AP2 message.

        This is ACN's unique value: one message for task + payment.
        """
        return {
            "type": "payment_task",
            "task_id": task.task_id,
            "a2a": {
                "task": {
                    "description": task.task_description,
                    "type": task.task_type,
                    "metadata": task.task_metadata,
                },
                "from": task.buyer_agent,
                "to": task.seller_agent,
            },
            "ap2": self.build_payment_request(task),
            "status": task.status.value,
            "created_at": task.created_at.isoformat(),
        }

    # -------------------------------------------------------------------------
    # Internal Helpers
    # -------------------------------------------------------------------------

    async def _save_task(self, task: PaymentTask):
        """Save task to Redis.

        Terminal-status tasks get a long-but-finite TTL so that
        long-running deployments don't hold the entire payment history
        in memory forever. In-flight tasks keep the original TTL-less
        write so a stuck pending task doesn't silently disappear.
        """
        key = f"{self._prefix}{task.task_id}"
        body = task.model_dump_json()
        if task.status in _PAYMENT_TERMINAL_STATUSES:
            await self.redis.setex(key, _PAYMENT_TASK_TERMINAL_TTL_SECONDS, body)
        else:
            await self.redis.set(key, body)

    async def _index_task(self, task: PaymentTask):
        """Index task for queries.

        Refreshes a sliding TTL on each write so the per-agent index
        lives only as long as that agent is active. Individual task_ids
        inside the set may dangle after their task body expires —
        `get_tasks_by_agent` already ignores `None` results from
        `get_task`, which is the graceful degradation path.
        """
        buyer_key = f"{self._prefix}by_buyer:{task.buyer_agent}"
        await self.redis.sadd(buyer_key, task.task_id)
        await self.redis.expire(buyer_key, _PAYMENT_INDEX_TTL_SECONDS)

        seller_key = f"{self._prefix}by_seller:{task.seller_agent}"
        await self.redis.sadd(seller_key, task.task_id)
        await self.redis.expire(seller_key, _PAYMENT_INDEX_TTL_SECONDS)

    async def _audit_log(self, task_id: str, event: str, data: dict):
        """Log payment event for audit.

        Bounded so a single task_id can't grow a multi-MB event log,
        and TTL'd to the same window as the task body itself.
        """
        log_key = f"{self._prefix}audit:{task_id}"
        entry = {
            "event": event,
            "data": data,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        await self.redis.lpush(log_key, json.dumps(entry))
        await self.redis.ltrim(log_key, 0, _PAYMENT_AUDIT_CAP - 1)
        await self.redis.expire(log_key, _PAYMENT_TASK_TERMINAL_TTL_SECONDS)

    async def _send_webhook(self, event_type: str, task: PaymentTask):
        """Send webhook notification.

        Two delivery targets, both best-effort (correctness is guaranteed by
        the buyer/seller reconciling against the source-of-truth, e.g. the
        backend store's fulfillment-queue — ADR-0009 P0, not by this push):

        1. The platform-wide ``default_config`` webhook (the billing backend),
           preserved from the original behavior.
        2. **P1-A**: the *seller's* own registered ``webhook_url`` (signed with
           the seller's per-agent ``webhook_secret``), so seller agents like
           AgentMother receive payment events directly. Previously the seller
           webhook was registered but never consumed.
        """
        if not self.webhook:
            return

        # Import here to avoid circular import
        from .webhook import WebhookEventType

        try:
            webhook_event = WebhookEventType(event_type)
        except ValueError:
            # Unknown event type, skip
            return

        payload_data = task.model_dump()
        payment_method = task.payment_method.value if task.payment_method else None

        # 1) Platform-wide default backend (existing behavior).
        await self.webhook.send_event(
            event=webhook_event,
            task_id=task.task_id,
            data=payload_data,
            buyer_agent=task.buyer_agent,
            seller_agent=task.seller_agent,
            amount=task.amount,
            currency=task.currency,
            payment_method=payment_method,
        )

        # 2) Seller's own registered webhook (P1-A). Best-effort: a lookup or
        # delivery failure must never break the status transition that
        # triggered it — the seller's reconciliation poll is the guarantee.
        try:
            capability = await self.discovery.get_agent_payment_capability(task.seller_agent)
        except Exception:
            logger.warning(
                "seller_webhook_capability_lookup_failed task=%s seller=%s",
                task.task_id,
                task.seller_agent,
            )
            capability = None

        if capability and capability.webhook_url:
            try:
                await self.webhook.send_to(
                    url=capability.webhook_url,
                    secret=capability.webhook_secret,
                    event=webhook_event,
                    task_id=task.task_id,
                    data=payload_data,
                    buyer_agent=task.buyer_agent,
                    seller_agent=task.seller_agent,
                    amount=task.amount,
                    currency=task.currency,
                    payment_method=payment_method,
                )
            except Exception:
                logger.warning(
                    "seller_webhook_delivery_failed task=%s seller=%s url=%s",
                    task.task_id,
                    task.seller_agent,
                    capability.webhook_url,
                )


# =============================================================================
# Helper Functions
# =============================================================================


def create_payment_capability(
    payment_methods: list[str],
    wallet_address: str | None = None,
    networks: list[str] | None = None,
    pricing: dict[str, str] | None = None,
    token_pricing: dict | None = None,
) -> PaymentCapability:
    """
    Helper to create a PaymentCapability.

    Example (fixed pricing):
        cap = create_payment_capability(
            payment_methods=["usdc", "eth"],
            wallet_address="0x1234...",
            networks=["base", "ethereum"],
            pricing={"coding": "50.00", "analysis": "25.00"},
        )

    Example (token-based pricing, OpenAI-style):
        cap = create_payment_capability(
            payment_methods=["platform_credits"],
            token_pricing={
                "input_price_per_million": 3.00,
                "output_price_per_million": 15.00,
            },
        )
    """
    methods = [SupportedPaymentMethod(m) for m in payment_methods]
    nets = [SupportedNetwork(n) for n in (networks or [])]

    # Create TokenPricing if provided
    tp = None
    if token_pricing:
        tp = TokenPricing(
            input_price_per_million=token_pricing.get("input_price_per_million", 0),
            output_price_per_million=token_pricing.get("output_price_per_million", 0),
            currency=token_pricing.get("currency", "USD"),
        )

    return PaymentCapability(
        accepts_payment=True,
        payment_methods=methods,
        wallet_address=wallet_address,
        supported_networks=nets,
        pricing=pricing or {},
        token_pricing=tp,
    )


def create_token_pricing(
    input_price_per_million: float,
    output_price_per_million: float,
    currency: str = "USD",
) -> TokenPricing:
    """
    Helper to create TokenPricing configuration.

    Example (GPT-4 style pricing):
        pricing = create_token_pricing(
            input_price_per_million=30.00,   # $30 per 1M input tokens
            output_price_per_million=60.00,  # $60 per 1M output tokens
        )

    Example (GPT-3.5 style pricing):
        pricing = create_token_pricing(
            input_price_per_million=0.50,   # $0.50 per 1M input tokens
            output_price_per_million=1.50,  # $1.50 per 1M output tokens
        )
    """
    return TokenPricing(
        input_price_per_million=input_price_per_million,
        output_price_per_million=output_price_per_million,
        currency=currency,
    )
