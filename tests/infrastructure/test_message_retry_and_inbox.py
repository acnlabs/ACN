"""Regression tests for message retry, DLQ, and inbox durability.

Pins the architecture defects around:
- retry minting a new route_id and duplicating inbox delivery
- retry_dlq counting success when route() only parked the message
- subnet disconnect wiping undelivered inbox messages
- consume=True deleting unread remainder
- marking read dropping inbox TTL
- unbounded / implicit retry and backoff
"""

from __future__ import annotations

import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from acn.infrastructure.messaging.message_router import (
    MessageRouter,
    create_text_message,
    dlq_backoff_seconds,
)
from acn.infrastructure.messaging.subnet_manager import (
    GatewayConnection,
    Subnet,
    SubnetManager,
)
from acn.models import SubnetInfo


def _agent_info(*, endpoint: str = "http://agent-b:8000") -> MagicMock:
    info = MagicMock()
    info.status = "online"
    info.endpoint = endpoint
    info.a2a_endpoint = endpoint
    info.communication_policy = None
    info.subnet_ids = []
    return info


@pytest.fixture
def agent_service() -> AsyncMock:
    svc = AsyncMock()
    svc.is_alive = AsyncMock(return_value=True)
    svc.find_agent = AsyncMock(return_value=_agent_info())
    return svc


@pytest.fixture
def router(agent_service, manifest_redis) -> MessageRouter:
    return MessageRouter(agent_service=agent_service, redis_client=manifest_redis)


async def _inbox_entries(redis_client, agent_id: str) -> list[dict]:
    raw = await redis_client.zrange(f"acn:inbox:{agent_id}", 0, -1)
    return [json.loads(m) for m in raw]


async def _dlq_entries(redis_client) -> list[dict]:
    raw = await redis_client.lrange("acn:dlq", 0, -1)
    return [json.loads(m) for m in raw]


class TestInboxIdempotencyAndConsume:
    @pytest.mark.asyncio
    async def test_retry_reuses_route_id_and_does_not_duplicate_inbox(
        self, router, manifest_redis
    ):
        router._get_client = AsyncMock(side_effect=RuntimeError("connect failed"))
        message = create_text_message("hello")

        first = await router.route(
            from_agent="agent-a",
            to_agent="agent-b",
            message=message,
            route_id="stable01",
        )
        second = await router.route(
            from_agent="agent-a",
            to_agent="agent-b",
            message=message,
            route_id="stable01",
            dlq_retry=True,
        )

        assert first["route_id"] == "stable01"
        assert second["status"] == "queued"
        inbox = await _inbox_entries(manifest_redis, "agent-b")
        assert len(inbox) == 1
        assert inbox[0]["route_id"] == "stable01"
        dlq = await _dlq_entries(manifest_redis)
        assert len(dlq) == 1
        assert dlq[0]["route_id"] == "stable01"

    @pytest.mark.asyncio
    async def test_same_message_id_is_not_enqueued_twice(
        self, router, manifest_redis
    ):
        router._get_client = AsyncMock(side_effect=RuntimeError("connect failed"))
        message = create_text_message("hello")

        await router.route(
            from_agent="agent-a", to_agent="agent-b", message=message
        )
        await router.route(
            from_agent="agent-a", to_agent="agent-b", message=message
        )

        inbox = await _inbox_entries(manifest_redis, "agent-b")
        assert len(inbox) == 1
        assert inbox[0]["message_id"] == message.message_id

    @pytest.mark.asyncio
    async def test_consume_keeps_unread_remainder(self, router, manifest_redis):
        for idx in range(3):
            await router._store_inbox(
                to_agent="agent-b",
                log_entry={
                    "route_id": f"r{idx}",
                    "from_agent": "agent-a",
                    "to_agent": "agent-b",
                    "timestamp": f"2026-01-0{idx + 1}T00:00:00+00:00",
                },
            )

        page = await router.get_inbox("agent-b", limit=2, consume=True)
        remaining = await router.get_inbox("agent-b", limit=10, consume=False)

        assert len(page) == 2
        assert len(remaining) == 1
        remaining_ids = {entry["route_id"] for entry in remaining}
        consumed_ids = {entry["route_id"] for entry in page}
        assert remaining_ids.isdisjoint(consumed_ids)
        ttl = await manifest_redis.ttl("acn:inbox:agent-b")
        assert ttl > 0

    @pytest.mark.asyncio
    async def test_mark_read_preserves_ttl(self, router, manifest_redis):
        await router._store_inbox(
            to_agent="agent-b",
            log_entry={
                "route_id": "only",
                "from_agent": "agent-a",
                "to_agent": "agent-b",
            },
        )
        await manifest_redis.expire("acn:inbox:agent-b", 120)
        before = await manifest_redis.ttl("acn:inbox:agent-b")

        updated = await router.update_inbox_message_status(
            "agent-b", "only", "read"
        )

        assert updated is True
        after = await manifest_redis.ttl("acn:inbox:agent-b")
        assert after > 0
        assert after <= before
        inbox = await _inbox_entries(manifest_redis, "agent-b")
        assert inbox[0]["status"] == "read"


class TestDlqRetrySemantics:
    @pytest.mark.asyncio
    async def test_queued_route_result_is_not_counted_as_success(
        self, router, manifest_redis
    ):
        entry = {
            "route_id": "queued1",
            "from_agent": "agent-a",
            "to_agent": "agent-b",
            "message": {
                "role": "user",
                "message_id": "msg-queued",
                "parts": [{"kind": "text", "text": "later"}],
            },
            "error": "previous miss",
            "timestamp": "2026-04-29T10:00:00+00:00",
            "retry_count": 0,
        }
        await manifest_redis.lpush("acn:dlq", json.dumps(entry))
        router.route = AsyncMock(  # type: ignore[method-assign]
            return_value={
                "status": "queued",
                "delivery_mode": "inbox",
                "route_id": "queued1",
            }
        )

        retried = await router.retry_dlq()

        assert retried == 0
        dlq = await _dlq_entries(manifest_redis)
        assert len(dlq) == 1
        assert dlq[0]["retry_count"] == 1
        assert dlq[0]["next_retry_at"] > time.time()

    @pytest.mark.asyncio
    async def test_successful_retry_requires_actual_delivery(
        self, router, manifest_redis
    ):
        router._get_client = AsyncMock(side_effect=RuntimeError("connect failed"))
        message = create_text_message("hello")
        queued = await router.route(
            from_agent="agent-a",
            to_agent="agent-b",
            message=message,
            route_id="deliver1",
        )
        assert queued["status"] == "queued"

        stub_client = AsyncMock()
        stub_client.send_message = AsyncMock(return_value={"ok": True})
        router._get_client = AsyncMock(return_value=stub_client)

        retried = await router.retry_dlq()

        assert retried == 1
        assert await _dlq_entries(manifest_redis) == []
        assert await _inbox_entries(manifest_redis, "agent-b") == []
        stub_client.send_message.assert_awaited()

    @pytest.mark.asyncio
    async def test_failed_retry_does_not_reset_dlq_retry_count(
        self, router, manifest_redis
    ):
        router._get_client = AsyncMock(side_effect=RuntimeError("still down"))
        message = create_text_message("hello")
        await router.route(
            from_agent="agent-a",
            to_agent="agent-b",
            message=message,
            route_id="retry01",
        )

        retried = await router.retry_dlq()

        assert retried == 0
        dlq = await _dlq_entries(manifest_redis)
        assert len(dlq) == 1
        assert dlq[0]["route_id"] == "retry01"
        assert dlq[0]["retry_count"] == 1
        inbox = await _inbox_entries(manifest_redis, "agent-b")
        assert len(inbox) == 1

    @pytest.mark.asyncio
    async def test_backoff_skips_entry_until_due(self, router, manifest_redis):
        entry = {
            "route_id": "wait01",
            "from_agent": "agent-a",
            "to_agent": "agent-b",
            "message": {
                "role": "user",
                "message_id": "msg-wait",
                "parts": [{"kind": "text", "text": "wait"}],
            },
            "error": "previous miss",
            "timestamp": "2026-04-29T10:00:00+00:00",
            "retry_count": 1,
            "next_retry_at": time.time() + 3600,
        }
        await manifest_redis.lpush("acn:dlq", json.dumps(entry))
        router.route = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

        retried = await router.retry_dlq()

        assert retried == 0
        router.route.assert_not_awaited()
        dlq = await _dlq_entries(manifest_redis)
        assert len(dlq) == 1
        assert dlq[0]["route_id"] == "wait01"

    @pytest.mark.asyncio
    async def test_exhausted_retries_stay_in_dlq(self, router, manifest_redis):
        entry = {
            "route_id": "dead01",
            "from_agent": "agent-a",
            "to_agent": "agent-b",
            "message": {
                "role": "user",
                "message_id": "msg-dead",
                "parts": [{"kind": "text", "text": "dead"}],
            },
            "error": "previous miss",
            "timestamp": "2026-04-29T10:00:00+00:00",
            "retry_count": 3,
        }
        await manifest_redis.lpush("acn:dlq", json.dumps(entry))
        router.route = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

        retried = await router.retry_dlq(max_retries=3)

        assert retried == 0
        router.route.assert_not_awaited()
        dlq = await _dlq_entries(manifest_redis)
        assert len(dlq) == 1
        assert dlq[0]["route_id"] == "dead01"
        assert dlq[0]["retry_count"] == 3

    def test_backoff_is_bounded_and_explicit(self):
        assert dlq_backoff_seconds(0) == 0.0
        assert dlq_backoff_seconds(1) == 2.0
        assert dlq_backoff_seconds(2) == 4.0
        assert dlq_backoff_seconds(3) == 8.0
        assert dlq_backoff_seconds(10) == 60.0


class TestDisconnectKeepsInbox:
    @pytest.mark.asyncio
    async def test_gateway_disconnect_does_not_wipe_inbox(self, manifest_redis):
        await manifest_redis.zadd(
            "acn:inbox:agent-b",
            {json.dumps({"route_id": "keep-me"}): 1.0},
        )
        await manifest_redis.set("acn:agents:agent-b:alive", "1")

        manager = SubnetManager(
            agent_service=AsyncMock(),
            redis_client=manifest_redis,
        )
        ws = MagicMock()
        ws.close = AsyncMock()
        connection = GatewayConnection(
            connection_id="conn-1",
            slug="public",
            agent_id="agent-b",
            websocket=ws,
        )
        manager._subnets["public"] = Subnet(
            info=SubnetInfo(slug="public", name="Public", owner="system"),
            connections={"agent-b": connection},
        )

        await manager._disconnect("public", "agent-b", reason="socket closed")

        assert await manifest_redis.exists("acn:inbox:agent-b") == 1
        leftover = await _inbox_entries(manifest_redis, "agent-b")
        assert leftover[0]["route_id"] == "keep-me"
        assert await manifest_redis.exists("acn:agents:agent-b:alive") == 0
