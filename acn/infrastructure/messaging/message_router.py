"""
Message Router

ACN Communication Layer core component.
Routes messages between agents using:
- ACN Registry for agent discovery
- Official A2A SDK for protocol communication

Based on: https://github.com/a2aproject/A2A
"""

import base64
import json
import logging
import time
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from inspect import isawaitable
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
import redis.asyncio as redis

# Official A2A SDK
from a2a.client import Client, ClientConfig, ClientFactory  # type: ignore[import-untyped]
from a2a.compat.v0_3.conversions import (  # type: ignore[import-untyped]
    to_compat_send_message_request,
    to_compat_stream_response,
    to_core_send_message_request,
)
from a2a.compat.v0_3.types import (  # type: ignore[import-untyped]
    DataPart,
    Message,
    MessageSendParams,
    Part,
    Role,
    SendMessageRequest,
    TextPart,
)
from a2a.types.a2a_pb2 import (  # type: ignore[import-untyped]
    AgentCapabilities,
    AgentCard,
    AgentInterface,
)
from a2a.utils.constants import (  # type: ignore[import-untyped]
    PROTOCOL_VERSION_0_3,
    VERSION_HEADER,
)
from jsonrpc.jsonrpc2 import JSONRPC20Request  # type: ignore[import-untyped]

from ...config import get_settings
from ...core.exceptions import PolicyRejected
from ...security import SSRFViolation, safe_resolve_target


class AttentionFeeWrongModeError(Exception):
    """Raised by ``MessageRouter.route`` when ``attention_fee`` was
    supplied but the policy decision routes to inbox / rejection.

    Phase 3 attention_fee semantics only make sense for the manifest
    flow: there is no ack step on inbox traffic, so locking funds
    against an open-mode recipient would be a silent loss. We surface
    this as a typed exception (caught by the route handler and mapped
    to ``ATTENTION_FEE_REQUIRES_MANIFEST_MODE`` 4xx) so the sender
    learns immediately that no escrow lock was created.
    """

    def __init__(self, *, recipient_id: str, actual_route: str) -> None:
        super().__init__(
            f"attention_fee requires manifest mode; "
            f"recipient {recipient_id!r} routes to {actual_route!r}"
        )
        self.recipient_id = recipient_id
        self.actual_route = actual_route


class ContentUrlWrongModeError(Exception):
    """Raised by ``MessageRouter.route`` when ``content_url`` was
    supplied but the policy decision routes to inbox / rejection.

    ``content_url`` is only meaningful for the manifest flow: in
    open/inbox mode ACN stores the full ``message`` payload in Redis,
    which defeats the self-hosted contract ("ACN never touches my
    content"). We surface this as a hard 4xx so the sender knows
    ACN did *not* skip payload storage, rather than silently ignoring
    the field.
    """

    def __init__(self, *, recipient_id: str, actual_route: str) -> None:
        super().__init__(
            f"content_url requires manifest mode; "
            f"recipient {recipient_id!r} routes to {actual_route!r}"
        )
        self.recipient_id = recipient_id
        self.actual_route = actual_route

# ``PolicyCheckService`` is only referenced for type hints; importing
# the submodule directly (rather than ``from ...services import ...``)
# avoids triggering ``services/__init__.py`` during this module's
# import, which is what would cause a circular dependency
# (services -> infrastructure -> services).
if TYPE_CHECKING:
    from ...services.agent_service import AgentService
    from ...services.allowlist_service import AllowlistService
    from ...services.policy_service import PolicyCheckService
    from ...services.session_service import SessionService
    from .manifest_dispatcher import ManifestDispatcher
    from .websocket_manager import WebSocketManager

logger = logging.getLogger(__name__)


def _agent_delivery_endpoint(agent_info: Any) -> str:
    """Return the direct A2A JSON-RPC delivery URL from new or legacy fields."""
    a2a_endpoint = getattr(agent_info, "a2a_endpoint", None)
    if isinstance(a2a_endpoint, str) and a2a_endpoint:
        return a2a_endpoint
    return agent_info.endpoint


def _queued_inbox_envelope(route_id: str) -> dict[str, Any]:
    """Message is parked for later pull.

    ``status`` is the result. ``delivery_mode`` is the pipe.
    """
    return {
        "status": "queued",
        "delivery_mode": "inbox",
        "route_id": route_id,
    }


# Global message audit trail. Stored as a Redis stream (not one string
# key per route_id) so memory is bounded by MAXLEN regardless of
# traffic. The previous `acn:messages:log:{route_id}` design grew at
# QPS × 604800 s × ~1 KB and had no consumers — it was pure debug
# trace that nothing ever read, so collapsing it to a single capped
# stream is safe.
MESSAGE_LOG_STREAM_KEY = "acn:messages:log:stream"
_INBOX_CAP = 50
_INBOX_TTL = 30 * 24 * 3600  # 30 days
# DLQ retry policy. ``retry_dlq`` is operator-triggered, so backoff is
# recorded on the entry (``next_retry_at``) rather than slept in-process.
# After ``_DLQ_MAX_RETRIES`` failed attempts the entry stays in the DLQ
# and is no longer auto-retried.
_DLQ_MAX_RETRIES = 3
_DLQ_MAX_RETRIES_CAP = 10
_DLQ_BACKOFF_BASE_SECONDS = 2.0
_DLQ_BACKOFF_MAX_SECONDS = 60.0
# ~100 K entries × ~1 KB/entry ≈ 100 MB hard ceiling. Approximate
# trimming (XADD MAXLEN ~) lets Redis keep the stream in whole radix
# nodes so the cost is amortized O(1) per write.
MESSAGE_LOG_STREAM_MAXLEN = 100_000

# Per-(message_type) hard cap on registered handlers. The list is kept
# in memory (not Redis), but the same process might be long-lived and
# callers might re-register on module reload / hot swap. A cap keeps
# the fan-out bounded no matter what the caller does. 32 is well above
# any realistic use (most call sites register one handler per type).
MAX_HANDLERS_PER_TYPE = 32


def dlq_backoff_seconds(retry_count: int) -> float:
    """Bounded exponential backoff after ``retry_count`` failed attempts."""
    if retry_count <= 0:
        return 0.0
    delay = _DLQ_BACKOFF_BASE_SECONDS * (2 ** (retry_count - 1))
    return min(_DLQ_BACKOFF_MAX_SECONDS, delay)


def _delivery_succeeded(result: Any) -> bool:
    """True only when ``route()`` actually handed the message to the agent.

    Inbox parking returns ``status=queued`` / ``delivery_mode=inbox``.
    That is a successful park, not a successful delivery, so DLQ retry
    must not count it as success.
    """
    if result is None:
        return False
    if isinstance(result, dict):
        status = result.get("status")
        mode = result.get("delivery_mode")
        if status == "queued" or mode == "inbox":
            return False
        return True
    return True


def _decode_redis_member(raw: Any) -> str:
    return raw.decode() if isinstance(raw, bytes) else raw


def _as_redis_list(value: Any) -> list[Any]:
    """Treat mock Redis replies as empty so unit tests keep working."""
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _message_id_attr(message: Any) -> str | None:
    mid = getattr(message, "message_id", None)
    if isinstance(mid, str) and mid:
        return mid
    return None


def _entry_message_id(entry: dict[str, Any]) -> str | None:
    mid = entry.get("message_id")
    if isinstance(mid, str) and mid:
        return mid
    payload = entry.get("message")
    if isinstance(payload, dict):
        nested = payload.get("message_id") or payload.get("messageId")
        if isinstance(nested, str) and nested:
            return nested
    return None


def relay_response_requests_inbox(relayed: dict) -> bool:
    """True when the agent asked ACN to keep the message in the inbox.

    ``acn listen`` sends ``x-acn-park-inbox: 1`` when the host door did not
    accept the message, so a live socket must not count as delivery.
    """
    headers = relayed.get("headers") or {}
    if not isinstance(headers, dict):
        return False
    for key, value in headers.items():
        if str(key).lower() == "x-acn-park-inbox" and str(value).strip() == "1":
            return True
    return False


class MessageRouter:
    """
    ACN Message Router

    Core responsibilities:
    1. Discover agent endpoints via ACN Registry
    2. Send messages using official A2A SDK
    3. Handle message logging and dead letter queue

    Usage:
        router = MessageRouter(agent_service, redis_client)

        # Route message to single agent
        response = await router.route(
            from_agent="chat-service",
            to_agent="cursor-agent",
            message=Message(role="user", parts=[TextPart(text="Generate login page")])
        )

        # Route with tag-based discovery
        response = await router.route_by_tag(
            from_agent="taskmaster",
            tags=["frontend", "react"],
            message=Message(role="user", parts=[TextPart(text="Implement UI")])
        )
    """

    def __init__(
        self,
        agent_service: "AgentService",
        redis_client: redis.Redis,
        policy_service: "PolicyCheckService | None" = None,
        manifest_dispatcher: "ManifestDispatcher | None" = None,
        allowlist_service: "AllowlistService | None" = None,
        ws_manager: "WebSocketManager | None" = None,
        session_service: "SessionService | None" = None,
    ):
        """
        Initialize Message Router

        Args:
            agent_service: ACN agent service for discovery + liveness.
                Replaces the legacy ``AgentRegistry`` (which read
                ``status`` from a Redis hash field that the new
                ``RedisAgentRepository`` no longer writes — see
                ``docs/agent-registry-removal.md`` for the migration
                record and the ``is_alive``-based offline pre-check).
            redis_client: Redis for logging and DLQ
            policy_service: Optional gateway-level access control. When
                provided, ``route()`` short-circuits inbound delivery
                with ``PolicyRejected`` for recipients whose
                ``communication_policy`` denies the sender. When
                ``None`` (e.g. legacy tests, scripts), the policy gate
                is bypassed and behaviour matches the pre-Phase-1
                rollout — that explicit opt-out is preserved so this
                change can land without rewiring every test fixture in
                a single PR.
            manifest_dispatcher: Phase 2 PR #1 manifest divert handler.
                Required when ``policy_service`` may emit
                ``PolicyDecision.route_to == "manifest"``; otherwise
                manifest-mode messages would surface a clear
                ``RuntimeError`` rather than silently fall through to
                inbox (which would defeat the recipient's opt-in).
                Defaulting to ``None`` keeps legacy tests working that
                don't exercise manifest mode at all. The dispatcher
                bundles ``ManifestService`` + WS + metrics, so this
                router only needs one collaborator reference.
            allowlist_service: Phase 2 PR #2 allowlist trust list.
                Required when ``policy_service`` may emit
                ``mode=allowlist`` decisions (i.e. once any agent has
                set their policy to that mode). The router threads
                ``AllowlistService.is_member`` into
                ``PolicyCheckService.check_inbound`` as the
                ``is_in_allowlist`` callback so the policy service
                stays a pure function (no IO dependencies on its
                own). When ``None`` and a recipient's policy is
                ``allowlist``, the policy service falls back to
                "divert to manifest" (its safety default) so the
                router does NOT crash — same accept-but-divert
                semantics as a normal non-member, just driven by the
                missing-collaborator path. See PR #2 plan P0-2 for
                the design rationale.
        """
        self.agent_service = agent_service
        self.redis = redis_client
        self.policy_service = policy_service
        self.manifest_dispatcher = manifest_dispatcher
        self.allowlist_service = allowlist_service
        # ADR-0012 Mode B: optional real-time relay over the agent's outbound
        # WebSocket. When ``None`` (legacy tests / scripts), relay-delivery
        # agents fall back to the inbox path — same as before this feature.
        self.ws_manager = ws_manager
        # Accepted sessions let the pair send the full message past
        # manifest / allowlist divert. ``None`` keeps the old gate.
        self.session_service = session_service

        # Cache of A2A clients by endpoint (capped to prevent unbounded growth)
        self._clients: dict[str, Client] = {}
        self._clients_max: int = 256

        # Message handlers for incoming messages
        self._handlers: dict[str, list[Callable]] = {}

        logger.info(
            "Message Router initialized (using official A2A SDK)",
        )

    async def _get_client(self, endpoint: str) -> Client:
        """
        Get or create A2A client for endpoint

        Args:
            endpoint: Agent A2A endpoint URL

        Returns:
            A2A client instance
        """
        # SSRF guard: resolve and verify the endpoint hostname BEFORE caching
        # the A2A client. Even though clients are cached per-endpoint URL,
        # we re-check on each cache miss; in practice that's once per (rare)
        # new agent + an invalidation when the cache evicts the entry.
        # ``allow_loopback`` follows ``dev_mode`` so local agents can keep
        # registering ``http://127.0.0.1:...`` endpoints in dev.
        settings = get_settings()
        try:
            await safe_resolve_target(endpoint, allow_loopback=settings.dev_mode)
        except SSRFViolation as e:
            logger.warning(
                "router_ssrf_blocked endpoint=%s reason=%s", endpoint, e
            )
            raise

        if endpoint not in self._clients:
            if len(self._clients) >= self._clients_max:
                # Evict the oldest entry to keep memory bounded
                oldest = next(iter(self._clients))
                try:
                    old_client = self._clients.pop(oldest)
                    await old_client.close()
                except Exception:
                    pass
            # ``follow_redirects=False``: a 3xx pointing to a private
            # address would otherwise sneak past the SSRF check above.
            #
            # Bounded connect timeout (ADR-0012): ``route()`` now ATTEMPTS the
            # direct push even when the Redis ``alive`` key is absent, so a
            # genuinely-down host must fail fast on connect instead of blocking
            # for the full read window. Read/write stay generous so a slow but
            # reachable agent is not cut off mid-response.
            httpx_client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=5.0),
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
                follow_redirects=False,
            )
            client_config = ClientConfig(
                httpx_client=httpx_client,
                streaming=False,
                supported_protocol_bindings=["JSONRPC"],
            )
            # Registered ACN endpoints are direct JSON-RPC targets, not
            # discovery base URLs. Build a minimal legacy card locally so the
            # a2a-sdk 1.x client uses its v0.3 compatibility transport without
            # first fetching endpoint/.well-known/agent-card.json.
            agent_card = AgentCard(
                supported_interfaces=[
                    AgentInterface(
                        url=endpoint,
                        protocol_binding="JSONRPC",
                        protocol_version="0.3.0",
                    )
                ],
                capabilities=AgentCapabilities(extended_agent_card=False),
                default_input_modes=[],
                default_output_modes=[],
                description="",
                skills=[],
                version="",
                name="",
            )
            self._clients[endpoint] = ClientFactory(client_config).create(
                agent_card,
            )
            logger.debug(f"Created A2A client for {endpoint}")

        return self._clients[endpoint]

    async def _send_message_with_client(
        self,
        client: Client,
        request: SendMessageRequest,
    ) -> Any:
        """Send a compat request through either a 1.x client or legacy test stub."""
        result = client.send_message(to_core_send_message_request(request))
        if hasattr(result, "__aiter__"):
            async for event in result:
                return to_compat_stream_response(event, request_id=request.id)
            return None
        if isawaitable(result):
            return await result
        return result

    async def close(self) -> None:
        """Close all cached A2A clients and their underlying httpx connections"""
        for endpoint, client in self._clients.items():
            try:
                await client.close()
            except Exception as e:
                logger.warning("failed_to_close_a2a_client", endpoint=endpoint, error=str(e))
        self._clients.clear()
        logger.info("message_router_closed", clients_cleared=True)

    async def _session_grants_full_send(self, from_agent: str, to_agent: str) -> bool:
        """An accepted, unexpired session lets this pair skip manifest divert."""
        if self.session_service is None:
            return False
        return await self.session_service.has_active_grant(from_agent, to_agent)

    async def route(
        self,
        from_agent: str,
        to_agent: str,
        message: Message,
        *,
        attention_fee: dict[str, Any] | None = None,
        content_url: str | None = None,
        content_hash: str | None = None,
        message_type: str | None = None,
        ttl_seconds: int | None = None,
        sender_subnet_ids: set[str] | None = None,
        route_id: str | None = None,
        dlq_retry: bool = False,
    ) -> Any:
        """
        Route an A2A message to a specific agent

        Args:
            from_agent: Source agent/service ID
            to_agent: Target agent ID
            message: A2A Message object (from a2a.types)
            attention_fee: Phase 3 economic-model field. When set,
                the sender is paying for the recipient's attention;
                the dispatcher locks the fee in escrow and only
                releases it on an explicit ack call. Only honoured
                when the policy decision routes to manifest — any
                other path raises ``AttentionFeeWrongModeError``
                so the caller cannot accidentally lock funds the
                recipient will never see (open/closed mode never
                triggers the ack flow).
            sender_subnet_ids: Pre-fetched subnet IDs of the sender.
                Used to compute subnet co-membership with the
                recipient for implicit trust bypass of manifest/
                allowlist modes. ``None`` skips the check (e.g.
                system callers).

        Returns:
            A2A response (Message or Task)

        Raises:
            ValueError: If target agent not found
            AttentionFeeWrongModeError: ``attention_fee`` was supplied
                but the policy decision routes to inbox / rejection.
            Exception: On delivery failure
        """
        # Reuse a caller-supplied id on DLQ retry so inbox parking stays
        # idempotent. First-time sends still mint a short opaque id.
        route_id = route_id or uuid4().hex[:8]
        # The caller id travels inside the message, same field on direct
        # delivery and relay. The recipient replies with another message
        # to this id; it does not depend on which delivery mode carried it.
        message = _with_sender(message, from_agent)

        logger.info(f"[{route_id}] Routing: {from_agent} -> {to_agent}")

        # 1. Discover agent endpoint via AgentService
        agent_info = await self.agent_service.find_agent(to_agent)
        if not agent_info:
            raise ValueError(f"Agent not found in ACN Registry: {to_agent}")

        # 1.5. Gateway-level access control (Phase 1) + manifest divert (Phase 2 PR #1).
        #
        # We check policy as early as possible — *before* the offline
        # inbox path and *before* any HTTP work — so a recipient with
        # ``communication_policy.mode == "closed"`` cannot have messages
        # parked in their inbox waiting for them to come online. The
        # rejection is a hard short-circuit: no _log_message (kept for
        # delivered traffic), no _store_inbox, no _store_dlq.
        #
        # Phase 2 introduces ``PolicyDecision.route_to``: when set to
        # ``"manifest"`` the router writes a manifest entry and pushes
        # a ``MANIFEST_NOTIFICATION`` WS event instead of going through
        # the inbox/HTTP path. The send is treated as accepted from the
        # sender's perspective (status="manifest", no PolicyRejected),
        # which matches the "accept-but-divert" mental model of the
        # manifest mode.
        #
        # ``policy_service`` is optional during the rollout window so
        # legacy tests / scripts that build a router without one keep
        # working unchanged. Production wiring (acn/api.py) installs it.
        if self.policy_service is not None:
            # Bind the allowlist callback only when the service is
            # wired — keeping ``is_in_allowlist=None`` for the
            # rollout-opt-out path lets ``PolicyCheckService`` apply
            # its safety fallback (divert to manifest on
            # ``mode=allowlist`` without a callback) instead of
            # crashing on a config mismatch.
            is_in_allowlist = (
                self.allowlist_service.is_member
                if self.allowlist_service is not None
                else None
            )
            # Compute subnet co-membership for implicit trust.
            # Reserved subnets ("public", "system") are excluded — they
            # contain all agents and would make the check meaningless.
            shared_subnets: set[str] | None = None
            if sender_subnet_ids is not None:
                recipient_subnets = set(
                    getattr(agent_info, "subnet_ids", None) or []
                )
                reserved = {"public", "system"}
                shared_subnets = (
                    (sender_subnet_ids - reserved) & (recipient_subnets - reserved)
                ) or None

            decision = await self.policy_service.check_inbound(
                sender_id=from_agent,
                recipient_id=to_agent,
                recipient_policy=agent_info.communication_policy,
                is_in_allowlist=is_in_allowlist,
                shared_subnet_ids=shared_subnets,
            )
            if not decision.allow:
                # Same surface as the Phase 1 ``check_inbound_or_raise``
                # path; we just inline the raise here so we can reuse
                # the decision object for the route_to branch above.
                assert decision.reason is not None, (
                    "PolicyDecision(allow=False) must always carry a reason"
                )
                raise PolicyRejected(
                    reason=decision.reason,
                    reject_reason=decision.reject_reason,
                    recipient_id=to_agent,
                )
            if decision.route_to == "manifest" and not await self._session_grants_full_send(
                from_agent, to_agent
            ):
                return await self._route_to_manifest(
                    route_id=route_id,
                    from_agent=from_agent,
                    to_agent=to_agent,
                    message=message,
                    attention_fee=attention_fee,
                    content_url=content_url,
                    content_hash=content_hash,
                    message_type=message_type,
                    ttl_seconds=ttl_seconds,
                )
            # attention_fee and content_url are both only meaningful
            # when the message enters the manifest flow. In inbox /
            # rejection mode the full message payload is stored / dropped
            # on ACN, so surfacing a hard error lets the sender know their
            # intent was not honoured rather than silently discarding it.
            if attention_fee is not None:
                raise AttentionFeeWrongModeError(
                    recipient_id=to_agent,
                    actual_route=decision.route_to or "inbox",
                )
            if content_url is not None:
                raise ContentUrlWrongModeError(
                    recipient_id=to_agent,
                    actual_route=decision.route_to or "inbox",
                )

        endpoint = _agent_delivery_endpoint(agent_info)
        logger.debug(f"[{route_id}] Discovered endpoint: {endpoint}")

        # 1.6. ADR-0012 Mode B relay delivery.
        #
        # A push-mode recipient (open / allowlist) with NO direct delivery URL
        # can only be a relay-delivery agent: registration rejects push mode
        # without a URL unless ``delivery="relay"`` was set, and manifest /
        # closed recipients were already diverted / rejected by the policy
        # gate above. Such agents hold an outbound WebSocket (`acn listen`),
        # so we push the message over it in real time and block for the
        # correlated reply — falling back to the inbox when the agent is not
        # currently connected. This is the ACN-mediated counterpart to the
        # gateway HTTP proxy relay (registry._relay_or_inbox).
        if not endpoint:
            return await self._route_relay_or_inbox(
                route_id=route_id,
                from_agent=from_agent,
                to_agent=to_agent,
                message=message,
            )

        # 2. Direct delivery (Mode A) — ADR-0012 "reachable == online".
        #
        #    We ATTEMPT the HTTP push regardless of the Redis ``alive`` key. A
        #    reachable agent whose heartbeat loop died (alive key expired) can
        #    still receive in real time; gating purely on heartbeat freshness
        #    would strand such an agent on the inbox forever, because a passive
        #    push-only agent never makes the authenticated calls that would
        #    implicitly renew the key. This mirrors Mode B, where "the WebSocket
        #    is connected" — not "a heartbeat is fresh" — defines online-ness.
        #
        #    The cost of probing a genuinely-down host is bounded by the short
        #    connect timeout on the httpx client (see ``_get_client``): a dead
        #    host fails fast instead of blocking for the full read timeout.
        #
        #    ``alive_now`` only selects whether a failed push is also queued
        #    for server-side DLQ retry. Both cases park the message and return
        #    the same queued envelope. Raising after the inbox write made
        #    HTTP callers see 500 and send the message again.
        #      - believed-online but failed  → inbox + DLQ + queued envelope
        #      - believed-offline and failed → inbox only + queued envelope
        alive_now = await self.agent_service.is_alive(to_agent)

        # Only the send itself is guarded by the failure handler. Post-delivery
        # bookkeeping (alive renewal, audit log) is deliberately OUTSIDE this
        # try: once the agent has the message, a Redis blip while recording it
        # must NOT be mistaken for a delivery failure (which would duplicate the
        # message to the inbox, queue a spurious DLQ retry, and raise to the
        # caller for a message that already arrived).
        # Wall-clock cost of the direct push attempt. Emitted on both paths so
        # production log aggregation can answer the #173 question — "is the
        # bounded connect-timeout probe to long-down Mode A agents a meaningful
        # cost?" — with evidence (group failed probes by to_agent + probe_ms)
        # before we decide whether a circuit breaker is worth building. Pure
        # observation: no new state, no gating.
        probe_started = time.monotonic()
        try:
            client = await self._get_client(endpoint)
            request = SendMessageRequest(
                id=route_id,
                params=MessageSendParams(message=message),
            )
            response = await self._send_message_with_client(client, request)

        except SSRFViolation:
            # A blocked endpoint is a security signal, not a delivery miss —
            # never silently divert it to the inbox; surface it to the caller.
            raise

        except Exception as e:
            probe_ms = (time.monotonic() - probe_started) * 1000.0
            # Record the real inbound-push failure (decoupled from ``alive``):
            # this is the source of truth for "can ACN actually reach this
            # agent right now?", independent of any heartbeat the agent emits.
            # Best-effort — never affects the delivery/inbox outcome below.
            await self.agent_service.record_inbound_delivery(
                to_agent, ok=False, probe_ms=probe_ms, error=str(e)
            )
            # Stable key=value tokens (stdlib logging here, not structlog) so
            # the event is greppable/aggregatable: a long-down agent shows up
            # as repeated direct_delivery_failed with believed_alive=False and
            # a probe_ms near the connect timeout.
            logger.info(
                "direct_delivery_failed route_id=%s to_agent=%s believed_alive=%s "
                "probe_ms=%.1f parked=inbox dlq=%s error=%r",
                route_id,
                to_agent,
                alive_now,
                probe_ms,
                alive_now,
                str(e),
            )
            await self._log_message(
                route_id=route_id,
                from_agent=from_agent,
                to_agent=to_agent,
                message=message,
                direction="inbound",
            )
            await self._store_inbox(
                to_agent=to_agent,
                log_entry={
                    "route_id": route_id,
                    "from_agent": from_agent,
                    "to_agent": to_agent,
                    "direction": "inbound",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "message_id": _message_id_attr(message),
                    "message": (
                        message.model_dump()
                        if hasattr(message, "model_dump")
                        else str(message)
                    ),
                },
            )

            if alive_now and not dlq_retry:
                # Unexpected miss: keep a server-side retry. The caller still
                # gets the queued envelope — the message is already in the inbox.
                # DLQ retry owns requeue itself, so it must not mint a second
                # DLQ row with retry_count reset to 0.
                await self._store_dlq(
                    route_id=route_id,
                    from_agent=from_agent,
                    to_agent=to_agent,
                    message=message,
                    error=str(e),
                )

            return _queued_inbox_envelope(route_id)

        # --- Reached only on a confirmed successful delivery. ---
        probe_ms = (time.monotonic() - probe_started) * 1000.0
        # A completed delivery is the strongest liveness signal there is, so
        # renew the alive TTL (touch_alive swallows its own errors). The audit
        # write is best-effort too: it records the real "outbound" direction
        # but must never turn a delivered message into a failure.
        await self.agent_service.touch_alive(to_agent)
        # A confirmed delivery is the ground truth for inbound reachability —
        # stamp it (and reset the failure streak) on the dedicated record, kept
        # separate from ``alive`` so "reachable" reflects real deliverability
        # rather than mere outbound activity. Best-effort; see record method.
        await self.agent_service.record_inbound_delivery(
            to_agent, ok=True, probe_ms=probe_ms
        )
        try:
            await self._log_message(
                route_id=route_id,
                from_agent=from_agent,
                to_agent=to_agent,
                message=message,
                direction="outbound",
            )
        except Exception as log_err:  # noqa: BLE001 — audit is non-critical
            logger.warning(
                f"[{route_id}] audit log after successful delivery failed: {log_err}"
            )
        logger.debug(f"[{route_id}] Received response: {type(response)}")
        # Same stable shape as the failure event so success/fail probe latency
        # is comparable in aggregation (baseline for the #173 cost question).
        logger.info(
            "direct_delivery_succeeded route_id=%s to_agent=%s believed_alive=%s "
            "probe_ms=%.1f",
            route_id,
            to_agent,
            alive_now,
            probe_ms,
        )
        await self._drop_delivered_inbox_copy(
            to_agent=to_agent,
            from_agent=from_agent,
            route_id=route_id,
            message=message,
        )
        return response

    # --- ADR-0012 Mode B: real-time relay over the agent's WebSocket ---

    _RELAY_TIMEOUT_SECONDS = 30.0

    def _build_relay_send_body(
        self, route_id: str, message: Message, *, method: str = "message/send"
    ) -> bytes:
        """Serialize ``message`` into a JSON-RPC request body for relay.

        Mirrors ``a2a.compat.v0_3.jsonrpc_transport.CompatJsonRpcTransport``
        so the bytes pushed over the WebSocket are byte-for-byte what a direct
        HTTP A2A POST would carry — the receiving agent's A2A server cannot
        tell the difference between Mode A (HTTP) and Mode B (relay).

        ``method`` selects the JSON-RPC method: ``message/send`` (default,
        non-streaming) or ``message/stream`` (ADR-0012 P2d #171 — the agent's
        A2A server answers with an SSE stream the relay chunks back).
        """
        compat_request = SendMessageRequest(
            id=route_id,
            params=MessageSendParams(message=message),
        )
        core_request = to_core_send_message_request(compat_request)
        req_v03 = to_compat_send_message_request(core_request, request_id=0)
        rpc_request = JSONRPC20Request(
            method=method,
            params=req_v03.params.model_dump(
                by_alias=True, exclude_none=True, mode="json"
            ),
            _id=route_id,
        )
        return json.dumps(dict(rpc_request.data)).encode("utf-8")

    @staticmethod
    def _decode_relay_envelope(relayed: dict[str, Any]) -> dict[str, Any]:
        """Decode the agent's relayed reply body into a JSON-RPC envelope dict."""
        body_text = relayed.get("body") or ""
        if relayed.get("body_encoding") == "base64":
            try:
                body_text = base64.b64decode(body_text).decode("utf-8", errors="replace")
            except Exception:
                body_text = ""
        if not body_text:
            return {}
        try:
            data = json.loads(body_text)
        except json.JSONDecodeError:
            return {"raw": body_text}
        return data if isinstance(data, dict) else {"result": data}

    async def _route_stream_relay(
        self,
        *,
        from_agent: str,
        to_agent: str,
        message: Message,
    ) -> AsyncGenerator[bytes, None]:
        """Stream from a relay-delivery agent over its WS channel (ADR-0012 P2d).

        Sends a ``message/stream`` request down the agent's outbound WebSocket
        and yields the raw SSE byte chunks it relays back, in order, until the
        stream ends. Yields the body bytes of a terminal ``a2a_response`` too
        (handler answered non-streaming). Raises ``LookupError`` when the agent
        holds no live WS connection (caller surfaces "offline").
        """
        if self.ws_manager is None:
            raise LookupError(
                f"Agent {to_agent!r} is relay-delivery but no WS relay is configured"
            )
        route_id = str(uuid4())
        body = self._build_relay_send_body(route_id, message, method="message/stream")
        logger.info(f"Starting relay stream: {from_agent} -> {to_agent}")
        async for frame in self.ws_manager.relay_request_to_agent_stream(
            to_agent,
            method="POST",
            path="/",
            headers={
                "content-type": "application/json",
                VERSION_HEADER.lower(): PROTOCOL_VERSION_0_3,
            },
            body=body,
            timeout=self._RELAY_TIMEOUT_SECONDS,
        ):
            ftype = frame.get("type")
            if ftype == "a2a_stream_chunk":
                raw, enc = frame.get("data") or "", frame.get("data_encoding")
            elif ftype == "a2a_response":
                raw, enc = frame.get("body") or "", frame.get("body_encoding")
            else:  # a2a_stream_end (or unknown) — terminates the stream
                continue
            if enc == "base64":
                try:
                    yield base64.b64decode(raw)
                except Exception:  # noqa: BLE001 — skip a malformed chunk
                    continue
            elif raw:
                yield raw.encode("utf-8") if isinstance(raw, str) else raw

    async def _route_relay_or_inbox(
        self,
        *,
        route_id: str,
        from_agent: str,
        to_agent: str,
        message: Message,
    ) -> dict[str, Any]:
        """Deliver to a relay-delivery agent in real time, else park in inbox.

        Returns a JSON-serialisable envelope:
        - ``delivery_mode="relay"`` with the agent's ``response`` payload when
          the agent was connected and replied.
        - ``delivery_mode="inbox"`` when no live WebSocket exists (or relay is
          not wired / timed out) — the recipient pulls it later.
        """
        if self.ws_manager is not None:
            try:
                relayed = await self.ws_manager.relay_request_to_agent(
                    to_agent,
                    method="POST",
                    path="/",
                    # Mirror the headers a direct HTTP A2A POST would send
                    # (CompatJsonRpcTransport) so the receiving agent cannot
                    # tell Mode A (HTTP) from Mode B (relay) — including the
                    # protocol version header some strict servers require.
                    headers={
                        "content-type": "application/json",
                        VERSION_HEADER.lower(): PROTOCOL_VERSION_0_3,
                    },
                    body=self._build_relay_send_body(route_id, message),
                    timeout=self._RELAY_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning(
                    f"[{route_id}] relay to {to_agent!r} timed out; parking in inbox"
                )
                relayed = None

            if relayed is not None and relay_response_requests_inbox(relayed):
                logger.info(
                    f"[{route_id}] relay to {to_agent!r} asked to park; delivering to inbox"
                )
                relayed = None

            if relayed is not None:
                await self._log_message(
                    route_id=route_id,
                    from_agent=from_agent,
                    to_agent=to_agent,
                    message=message,
                    direction="outbound",
                )
                envelope = self._decode_relay_envelope(relayed)
                logger.info(f"[{route_id}] Delivered to {to_agent!r} via WS relay")
                await self._drop_delivered_inbox_copy(
                    to_agent=to_agent,
                    from_agent=from_agent,
                    route_id=route_id,
                    message=message,
                )
                return {
                    "status": "delivered",
                    "delivery_mode": "relay",
                    "route_id": route_id,
                    "message_id": _message_id_attr(message),
                    "response": envelope.get("result", envelope),
                }

        # No live WS connection (or relay not wired / timed out): the agent is
        # a relay-delivery agent that is currently offline. Park the full
        # message in its inbox so it can pull on reconnect — identical
        # semantics to the offline path for direct-push agents.
        logger.info(
            f"[{route_id}] Relay agent {to_agent!r} offline; delivering to inbox"
        )
        log_entry = {
            "route_id": route_id,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "direction": "inbound",
            "timestamp": datetime.now(UTC).isoformat(),
            "message_id": _message_id_attr(message),
            "message": (
                message.model_dump() if hasattr(message, "model_dump") else str(message)
            ),
        }
        await self._log_message(
            route_id=route_id,
            from_agent=from_agent,
            to_agent=to_agent,
            message=message,
            direction="inbound",
        )
        await self._store_inbox(to_agent=to_agent, log_entry=log_entry)
        return _queued_inbox_envelope(route_id)

    async def route_by_tag(
        self,
        from_agent: str,
        tags: list[str],
        message: Message,
        prefer_online: bool = True,
    ) -> Any:
        """
        Discover agent by tags and route message

        Args:
            from_agent: Source agent/service ID
            tags: Required tags for target agent
            message: A2A Message object
            prefer_online: Prefer online agents

        Returns:
            A2A response

        Raises:
            ValueError: If no suitable agent found
        """
        # Discover agents with required tags.
        # ``AgentService.search_agents`` treats ``status="all"`` as
        # "no liveness filter" (the legacy ``AgentRegistry`` used
        # ``None`` here, which collapsed to "no match" — see audit
        # report). Translating prefer_online=False → "all" finally
        # makes that branch reachable.
        status = "online" if prefer_online else "all"
        agents = await self.agent_service.search_agents(
            tags=tags,
            status=status,
        )

        if not agents:
            # Fallback: try without liveness filter
            if prefer_online:
                agents = await self.agent_service.search_agents(
                    tags=tags, status="all"
                )

            if not agents:
                raise ValueError(f"No agents found with tags: {tags}")

        # Select best agent (simple: first match)
        # TODO: Add load balancing, tag scoring
        target_agent = agents[0]

        logger.info(f"Discovered agent {target_agent.agent_id} for tags {tags}")

        return await self.route(
            from_agent=from_agent,
            to_agent=target_agent.agent_id,
            message=message,
        )

    async def route_stream(
        self,
        from_agent: str,
        to_agent: str,
        message: Message,
    ) -> AsyncGenerator[Any, None]:
        """
        Route message with SSE streaming response

        Args:
            from_agent: Source agent/service ID
            to_agent: Target agent ID
            message: A2A Message object

        Yields:
            SSE events from target agent
        """
        # Discover endpoint
        agent_info = await self.agent_service.find_agent(to_agent)
        if not agent_info:
            raise ValueError(f"Agent not found: {to_agent}")

        endpoint = _agent_delivery_endpoint(agent_info)
        # ADR-0012 P2d (#171): a relay-delivery agent has no direct endpoint —
        # stream over its outbound WebSocket instead of dialing it. Yields the
        # agent's raw SSE byte chunks verbatim (the bytes ARE the agent's
        # text/event-stream); there is no A2A client object to wrap as in the
        # Mode-A path below. Raises LookupError when the agent is offline.
        if not endpoint:
            async for chunk in self._route_stream_relay(
                from_agent=from_agent, to_agent=to_agent, message=message
            ):
                yield chunk
            return
        logger.info(f"Starting stream: {from_agent} -> {to_agent}")

        # Get A2A client and stream
        client = await self._get_client(endpoint)

        request = SendMessageRequest(
            id=str(uuid4()),
            params=MessageSendParams(message=message),
        )
        result = client.send_message(to_core_send_message_request(request))
        if hasattr(result, "__aiter__"):
            async for event in result:
                yield to_compat_stream_response(event, request_id=request.id)
            return
        if isawaitable(result):
            yield await result
            return
        yield result

    async def register_handler(
        self,
        message_type: str,
        handler: Callable,
    ) -> None:
        """
        Register handler for incoming messages.

        Idempotent: registering the same (type, handler) pair twice is a
        no-op, which matters for long-running processes that re-enter
        bootstrap paths (module reload, hot-reconnect on a flaky link,
        retry loops around startup). A hard cap of
        `MAX_HANDLERS_PER_TYPE` protects against a misbehaving caller
        fan-out-ing unique closures per retry.

        Args:
            message_type: Type of message to handle
            handler: Async handler function

        Raises:
            ValueError: if the per-type cap is reached.
        """
        bucket = self._handlers.setdefault(message_type, [])

        if handler in bucket:
            # Silent dedupe — callers doing idempotent startup get what
            # they want (no-op on re-register) without extra bookkeeping.
            return

        if len(bucket) >= MAX_HANDLERS_PER_TYPE:
            raise ValueError(
                f"handler cap reached for message_type={message_type!r}: "
                f"already {len(bucket)} registered (max "
                f"{MAX_HANDLERS_PER_TYPE}); refusing to register more"
            )

        bucket.append(handler)
        logger.info(
            f"Registered handler for: {message_type} "
            f"(now {len(bucket)}/{MAX_HANDLERS_PER_TYPE})"
        )

    async def unregister_handler(
        self,
        message_type: str,
        handler: Callable,
    ) -> bool:
        """Remove a previously registered (type, handler) pair.

        Returns:
            True if the handler was found and removed; False otherwise.
            Empty buckets are cleaned up to keep `_handlers` from
            accumulating keys for long-gone types.
        """
        bucket = self._handlers.get(message_type)
        if not bucket or handler not in bucket:
            return False
        bucket.remove(handler)
        if not bucket:
            del self._handlers[message_type]
        return True

    async def handle_incoming(
        self,
        from_agent: str,
        message: Message,
    ) -> None:
        """
        Handle incoming A2A message

        Args:
            from_agent: Source agent ID
            message: A2A Message object
        """
        # Determine message type from data part
        message_type = "unknown"
        for part in message.parts:
            if isinstance(part, DataPart):
                data = part.data
                if "notification_type" in data:
                    message_type = data["notification_type"]
                elif "type" in data:
                    message_type = data["type"]
                break

        logger.info(f"Handling incoming message type: {message_type}")

        # Call registered handlers
        if message_type in self._handlers:
            for handler in self._handlers[message_type]:
                try:
                    await handler(from_agent, message)
                except Exception as e:
                    logger.error(f"Handler error: {e}")

        # Also call wildcard handlers
        if "*" in self._handlers:
            for handler in self._handlers["*"]:
                try:
                    await handler(from_agent, message)
                except Exception as e:
                    logger.error(f"Wildcard handler error: {e}")

    async def ack_inbox(
        self,
        agent_id: str,
        route_ids: list[str],
    ) -> int:
        """Precisely remove specific messages from an agent's offline inbox.

        Unlike ``get_inbox(consume=True)`` which removes only the returned
        page, this method removes the messages matching the supplied
        ``route_ids``. This is safe to call while another process is also
        writing to the inbox (no full-key delete, only targeted ZREM).

        The inbox sorted set stores full JSON blobs as members.  Because we cannot
        ZREM by a sub-field, we do a single ZRANGE to fetch all members (bounded
        by _INBOX_CAP ≤ 50), filter in Python, then pipeline the ZREM calls.

        Args:
            agent_id: Agent whose inbox to acknowledge.
            route_ids: List of ``route_id`` values to remove.

        Returns:
            Number of messages actually removed.
        """
        key = f"acn:inbox:{agent_id}"
        route_id_set = set(route_ids)

        raw_members = _as_redis_list(await self.redis.zrange(key, 0, -1))
        to_remove: list[str] = []
        for raw in raw_members:
            member = _decode_redis_member(raw)
            try:
                entry = json.loads(member)
                if entry.get("route_id") in route_id_set:
                    to_remove.append(member)
            except (json.JSONDecodeError, TypeError):
                pass

        if not to_remove:
            return 0

        # ZREM accepts multiple members in a single command — no pipeline needed.
        await self.redis.zrem(key, *to_remove)
        return len(to_remove)

    async def _drop_delivered_inbox_copy(
        self,
        *,
        to_agent: str,
        from_agent: str,
        route_id: str,
        message: Message,
    ) -> None:
        """Remove a parked inbox copy after the agent actually received it."""
        key = f"acn:inbox:{to_agent}"
        message_id = _message_id_attr(message)
        raw_members = _as_redis_list(await self.redis.zrange(key, 0, -1))
        to_remove: list[str] = []
        for raw in raw_members:
            member = _decode_redis_member(raw)
            try:
                entry = json.loads(member)
            except (json.JSONDecodeError, TypeError):
                continue
            same_route = entry.get("route_id") == route_id
            same_message = (
                isinstance(message_id, str)
                and message_id
                and entry.get("from_agent") == from_agent
                and _entry_message_id(entry) == message_id
            )
            if same_route or same_message:
                to_remove.append(member)
        if to_remove:
            await self.redis.zrem(key, *to_remove)

    async def update_inbox_message_status(
        self,
        agent_id: str,
        route_id: str,
        status: str,
    ) -> bool:
        """Update the lifecycle status of a specific inbox message.

        The inbox ZSET stores opaque JSON blobs as members — in-place field
        updates require a ZRANGE scan to locate the member, ZREM to remove it,
        then ZADD to re-insert with the updated status field.  The score
        (timestamp) is preserved so ordering is unchanged.

        Args:
            agent_id: Agent whose inbox to update.
            route_id: ``route_id`` of the message to update.
            status: New status value (``"unread"``, ``"read"``, ``"processed"``).

        Returns:
            True if the message was found and updated, False if not found.
        """
        key = f"acn:inbox:{agent_id}"
        raw_members = _as_redis_list(
            await self.redis.zrange(key, 0, -1, withscores=True)
        )
        ttl = await self.redis.ttl(key)
        remaining_ttl = ttl if isinstance(ttl, int) and ttl > 0 else _INBOX_TTL
        for item in raw_members:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            raw, score = item
            member = _decode_redis_member(raw)
            try:
                entry = json.loads(member)
            except (json.JSONDecodeError, TypeError):
                continue
            if entry.get("route_id") == route_id:
                entry["status"] = status
                updated_member = json.dumps(entry)
                pipe = self.redis.pipeline(transaction=True)
                pipe.zrem(key, member)
                pipe.zadd(key, {updated_member: score})
                # ZREM of the last member deletes the key; ZADD recreates it
                # without a TTL. Restore the remaining lifetime either way.
                pipe.expire(key, remaining_ttl)
                await pipe.execute()
                return True
        return False

    async def get_inbox(
        self,
        agent_id: str,
        limit: int = 100,
        consume: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Get offline inbox for an agent.

        Returns messages that arrived while the agent was unreachable.
        Pass consume=True to acknowledge only the returned page; unread
        remainder stays in the inbox.

        Args:
            agent_id: Agent ID
            limit: Max messages to return
            consume: If True, remove only the returned members after reading

        Returns:
            List of pending message records, newest first
        """
        key = f"acn:inbox:{agent_id}"
        raw_messages = _as_redis_list(
            await self.redis.zrevrange(key, 0, limit - 1)
        )

        if consume and raw_messages:
            members = [_decode_redis_member(m) for m in raw_messages]
            await self.redis.zrem(key, *members)

        decoded: list[dict[str, Any]] = []
        for raw in raw_messages:
            member = _decode_redis_member(raw)
            decoded.append(json.loads(member))
        return decoded

    async def _log_message(
        self,
        route_id: str,
        from_agent: str,
        to_agent: str,
        message: Any,
        direction: str,
    ):
        """Append a routing event to the bounded audit stream.

        We used to SETEX one string per route_id (7-day TTL). At 1M
        msg/day that's ~1 M × 7 = 7 M keys of 0.5–2 KB each, ~1–14 GB
        steady-state with no consumers — it was debug-only trace. A
        capped Redis stream (XADD ... MAXLEN ~ N) holds the same
        information under a fixed memory ceiling and is still queryable
        via XRANGE / XREVRANGE.
        """
        timestamp = datetime.now(UTC).isoformat()

        if hasattr(message, "model_dump"):
            msg_data = message.model_dump()
        elif hasattr(message, "to_dict"):
            msg_data = message.to_dict()
        else:
            msg_data = str(message)

        await self.redis.xadd(
            MESSAGE_LOG_STREAM_KEY,
            {
                "route_id": route_id,
                "from_agent": from_agent,
                "to_agent": to_agent,
                "direction": direction,
                "timestamp": timestamp,
                # Stream fields must be strings/bytes/int/float, so we
                # serialize the payload here. Readers XRANGE + json.loads.
                "message": json.dumps(msg_data),
            },
            maxlen=MESSAGE_LOG_STREAM_MAXLEN,
            approximate=True,
        )

    async def _route_to_manifest(
        self,
        *,
        route_id: str,
        from_agent: str,
        to_agent: str,
        message: Message,
        attention_fee: dict[str, Any] | None = None,
        content_url: str | None = None,
        content_hash: str | None = None,
        message_type: str | None = None,
        ttl_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Phase 2 PR #1: divert inbound message into manifest queue.

        Thin wrapper that forwards to ``ManifestDispatcher`` (the
        shared helper used by both the router and the subnet
        manager). The dispatcher handles storage, WS notification,
        and metric counting; this method's only job is to surface
        the result in the router's ``route()`` response shape so the
        caller (``POST /send`` etc.) gets a consistent
        ``{"status": "notified", "delivery_mode": "manifest", ...}`` envelope.

        We don't ``_log_message`` here: the send was accepted, but
        actual delivery is deferred. Logging as ``direction=
        outbound`` would conflate with HTTP-delivered traffic;
        ``inbound`` would conflate with the inbox path. The manifest
        queue itself is the audit trail (every entry carries
        sender_id + ts).
        """
        if self.manifest_dispatcher is None:
            # Configuration error: policy says "route to manifest"
            # but the router has no dispatcher. Fail loudly rather
            # than silently dropping (which would surface as
            # messages disappearing without trace) or fail-open to
            # inbox (which would defeat the recipient's
            # manifest-mode opt-in).
            raise RuntimeError(
                "manifest mode requested but ManifestDispatcher is not wired; "
                "construct MessageRouter with manifest_dispatcher=... or set "
                "the recipient's communication_policy back to open/closed"
            )

        entry = await self.manifest_dispatcher.dispatch(
            owner_id=to_agent,
            sender_id=from_agent,
            message=message,
            path="router",
            route_id=route_id,
            attention_fee=attention_fee,
            content_url=content_url,
            content_hash=content_hash,
            message_type=message_type,
            ttl_seconds=ttl_seconds,
        )
        # ``status`` is the delivery result. ``delivery_mode`` still says
        # which pipe was used.
        response: dict[str, Any] = {
            "status": "notified",
            "delivery_mode": "manifest",
            "route_id": route_id,
            "mid": entry.mid,
            "ts": entry.ts_ms,
        }
        if entry.content_url:
            response["content_url"] = entry.content_url
            if entry.content_hash:
                response["content_hash"] = entry.content_hash
        attn = entry.extra.get("attention_fee") if entry.extra else None
        if isinstance(attn, dict) and attn.get("escrow_id"):
            response["attention_fee"] = {
                "escrow_id": attn["escrow_id"],
                "amount": attn.get("amount"),
                "currency": attn.get("currency"),
                "status": "locked",
            }
        return response

    async def _store_inbox(self, to_agent: str, log_entry: dict[str, Any]) -> None:
        """
        Store a failed-delivery message in the recipient's offline inbox.

        The inbox is a bounded sorted set (score = unix timestamp).
        Oldest messages are evicted when the cap is reached; the key expires
        automatically after _INBOX_TTL seconds so inactive agents don't consume
        Redis memory indefinitely.

        The three Redis commands are pipelined (non-transactional) so they
        consume a single round-trip instead of three.  Strict atomicity is not
        required here: all three commands target the same key and are ordered
        correctly within the pipeline.

        Args:
            to_agent: Recipient agent ID
            log_entry: Message log dict to persist
        """
        key = f"acn:inbox:{to_agent}"
        log_entry.setdefault("status", "unread")
        route_id = log_entry.get("route_id")
        from_agent = log_entry.get("from_agent")
        message_id = _entry_message_id(log_entry)
        existing = _as_redis_list(await self.redis.zrange(key, 0, -1))
        for raw in existing:
            member = _decode_redis_member(raw)
            try:
                entry = json.loads(member)
            except (json.JSONDecodeError, TypeError):
                continue
            same_route = bool(route_id) and entry.get("route_id") == route_id
            same_message = (
                bool(message_id)
                and entry.get("from_agent") == from_agent
                and _entry_message_id(entry) == message_id
            )
            if same_route or same_message:
                # Retry of the same parked message: keep the original row
                # and refresh TTL so the inbox does not expire early.
                await self.redis.expire(key, _INBOX_TTL)
                return

        score = datetime.now(UTC).timestamp()
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.zadd(key, {json.dumps(log_entry): score})
            pipe.zremrangebyrank(key, 0, -(_INBOX_CAP + 1))
            pipe.expire(key, _INBOX_TTL)
            await pipe.execute()

    async def _store_dlq(
        self,
        route_id: str,
        from_agent: str,
        to_agent: str,
        message: Message,
        error: str,
    ):
        """Store failed message in dead letter queue"""
        # Serialize message
        if hasattr(message, "model_dump"):
            msg_data = message.model_dump()
        else:
            msg_data = str(message)

        existing = _as_redis_list(await self.redis.lrange("acn:dlq", 0, 9999))
        for raw in existing:
            member = _decode_redis_member(raw)
            try:
                queued = json.loads(member)
            except (json.JSONDecodeError, TypeError):
                continue
            if queued.get("route_id") == route_id:
                logger.info(
                    "dlq_duplicate_skipped route_id=%s to_agent=%s",
                    route_id,
                    to_agent,
                )
                return

        dlq_entry = {
            "route_id": route_id,
            "from_agent": from_agent,
            "to_agent": to_agent,
            "message": msg_data,
            "error": error,
            "timestamp": datetime.now(UTC).isoformat(),
            "retry_count": 0,
        }

        await self.redis.lpush("acn:dlq", json.dumps(dlq_entry))
        # Cap DLQ to prevent unbounded Redis memory growth (keep newest 10,000 entries)
        await self.redis.ltrim("acn:dlq", 0, 9999)
        logger.warning(f"Message {route_id} added to DLQ")

    async def retry_dlq(self, max_retries: int = 3, batch_limit: int = 100) -> int:
        """
        Retry messages in dead letter queue

        Args:
            max_retries: Maximum retry attempts per message (capped at 10)
            batch_limit: Maximum messages to process per call to prevent long blocking

        Returns:
            Number of messages whose retry actually delivered
        """
        max_retries = min(max(int(max_retries), 1), _DLQ_MAX_RETRIES_CAP)
        success_count = 0
        processed = 0
        deferred: list[dict[str, Any]] = []
        now = time.time()

        while processed < batch_limit:
            entry_json = await self.redis.rpop("acn:dlq")
            if not entry_json:
                break

            processed += 1
            if isinstance(entry_json, bytes):
                entry_json = entry_json.decode()
            entry = json.loads(entry_json)
            retry_count = int(entry.get("retry_count") or 0)

            if retry_count >= max_retries:
                # Exhausted retries stay in the DLQ for operator inspection.
                logger.error(
                    "dlq_retries_exhausted route_id=%s retry_count=%s max_retries=%s",
                    entry.get("route_id"),
                    retry_count,
                    max_retries,
                )
                deferred.append(entry)
                continue

            next_retry_at = entry.get("next_retry_at")
            if isinstance(next_retry_at, (int, float)) and next_retry_at > now:
                deferred.append(entry)
                continue

            entry["retry_count"] = retry_count + 1

            try:
                # Restore the stored A2A message as-is. ``_store_dlq`` writes
                # ``model_dump()``, which keeps every part kind (text, data,
                # file). Rebuilding by hand used to keep only text and data,
                # so a retried file never left the queue.
                message = _message_from_stored_payload(entry["message"])

                result = await self.route(
                    from_agent=entry["from_agent"],
                    to_agent=entry["to_agent"],
                    message=message,
                    route_id=entry.get("route_id"),
                    dlq_retry=True,
                )

                if _delivery_succeeded(result):
                    success_count += 1
                    logger.info(f"DLQ message {entry['route_id']} delivered")
                else:
                    logger.info(
                        "dlq_retry_not_delivered route_id=%s retry_count=%s",
                        entry.get("route_id"),
                        entry["retry_count"],
                    )
                    self._schedule_dlq_requeue(entry, max_retries, deferred)

            except PolicyRejected as e:
                # The recipient's communication_policy now denies this
                # sender. We honor the recipient's *current* intent
                # rather than the intent at the time the message
                # entered DLQ: an agent that flips to ``closed`` while
                # offline should not have stale messages forced into
                # their inbox the moment retry_dlq runs.
                #
                # Drop without requeue. The structured
                # "dlq_dropped_by_policy" prefix lets operators grep
                # this apart from genuine retry failures.
                logger.warning(
                    "dlq_dropped_by_policy"
                    " route_id=%s from_agent=%s to_agent=%s reason=%s",
                    entry.get("route_id"),
                    entry.get("from_agent"),
                    entry.get("to_agent"),
                    e.reason,
                )

            except Exception as e:
                logger.error(f"DLQ retry failed: {e}")
                self._schedule_dlq_requeue(entry, max_retries, deferred)

        for item in deferred:
            await self.redis.lpush("acn:dlq", json.dumps(item))
        if deferred:
            await self.redis.ltrim("acn:dlq", 0, 9999)

        return success_count

    def _schedule_dlq_requeue(
        self,
        entry: dict[str, Any],
        max_retries: int,
        deferred: list[dict[str, Any]],
    ) -> None:
        """Keep a failed retry in the DLQ, with backoff until attempts run out."""
        retry_count = int(entry.get("retry_count") or 0)
        if retry_count >= max_retries:
            entry.pop("next_retry_at", None)
            logger.error(
                "dlq_retries_exhausted route_id=%s retry_count=%s max_retries=%s",
                entry.get("route_id"),
                retry_count,
                max_retries,
            )
        else:
            entry["next_retry_at"] = time.time() + dlq_backoff_seconds(retry_count)
        deferred.append(entry)


def _with_sender(message: Message, from_agent: str) -> Message:
    """Record the authenticated sender on the message.

    Overwrites any client-supplied ``metadata.from_agent``. Routing knows
    who sent this; the recipient must not have to trust the body.
    """
    if not isinstance(message, Message):
        return message
    metadata = getattr(message, "metadata", None)
    current = dict(metadata) if isinstance(metadata, dict) else {}
    current["from_agent"] = from_agent
    return message.model_copy(update={"metadata": current})


def _message_from_stored_payload(msg_data: Any) -> Message:
    """Rebuild an A2A ``Message`` from a DLQ or inbox payload.

    Validates the stored object through the SDK, so text, data, and file
    parts all survive. ``message_id`` is filled in when a hand-edited entry
    has neither snake_case nor camelCase id — ``Message`` rejects a missing
    id, and that used to bounce the entry forever between rpop and lpush.
    """
    if not isinstance(msg_data, dict):
        raise ValueError("stored message payload is not an object")
    rebuilt_message_id = (
        msg_data.get("message_id")
        or msg_data.get("messageId")
        or f"dlq-{uuid4().hex[:12]}"
    )
    payload = {
        k: v
        for k, v in msg_data.items()
        if k not in ("message_id", "messageId")
    }
    if "role" not in payload:
        payload["role"] = "user"
    return Message.model_validate({**payload, "message_id": rebuilt_message_id})


# =============================================================================
# Helper functions for creating A2A messages
# =============================================================================


def create_text_message(text: str, role: Role = Role.user) -> Message:
    """
    Create a simple text message

    Args:
        text: Message text
        role: Role.user or Role.agent

    Returns:
        A2A Message object
    """
    parts: list[Part] = [TextPart(text=text)]
    return Message(
        role=role,
        parts=parts,
        message_id=f"msg-{uuid4().hex[:12]}",
    )


def create_data_message(
    data: dict[str, Any],
    text: str | None = None,
    role: Role = Role.user,
) -> Message:
    """
    Create a message with structured data

    Args:
        data: Structured data
        text: Optional text description
        role: Role.user or Role.agent

    Returns:
        A2A Message object
    """
    parts: list[Part] = []
    if text:
        parts.append(TextPart(text=text))
    parts.append(DataPart(data=data))
    return Message(
        role=role,
        parts=parts,
        message_id=f"msg-{uuid4().hex[:12]}",
    )


def create_notification_message(
    notification_type: str,
    content: str,
    metadata: dict[str, Any],
) -> Message:
    """
    Create a notification message (for group chat @mention, etc.)

    Args:
        notification_type: Type of notification
        content: Text content
        metadata: Additional metadata

    Returns:
        A2A Message object
    """
    parts: list[Part] = [
        TextPart(text=content),
        DataPart(
            data={
                "notification_type": notification_type,
                **metadata,
            }
        ),
    ]
    return Message(
        role=Role.user,
        parts=parts,
        message_id=f"msg-{uuid4().hex[:12]}",
    )
