from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bson import ObjectId
from redis.exceptions import RedisError

from app.domain.orders import OrderResponse, OrderStatus, StatusHistoryEntry
from app.services.order_updates import (
    ORDER_EVENTS_CHANNEL,
    LineOrderStatusNotifier,
    OrderEventBroker,
    OrderEventRelay,
    OrderUpdateDispatcher,
    deliver_order_event,
    serialize_order_event,
)


def order(status: OrderStatus = OrderStatus.PENDING) -> OrderResponse:
    now = datetime.now(UTC)
    return OrderResponse(
        id=str(ObjectId()),
        user_id=str(ObjectId()),
        items=[],
        subtotal=Decimal("0"),
        total=Decimal("0"),
        status=status,
        status_history=[StatusHistoryEntry(status=status, changed_at=now)],
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_order_event_broker_fans_out_latest_bounded_event() -> None:
    broker = OrderEventBroker(queue_size=1)
    first = order()
    latest = order(OrderStatus.CONFIRMED)

    async with broker.subscribe() as queue:
        broker.publish(first)
        broker.publish(latest)
        event = queue.get_nowait()

    assert event.name == "order.updated"
    assert event.order.id == latest.id


@pytest.mark.asyncio
async def test_line_notifier_uses_internal_line_identity_only_for_status_updates() -> None:
    users = AsyncMock()
    users.get_line_user_id.return_value = "line-recipient"
    notifier = LineOrderStatusNotifier(
        settings=SimpleNamespace(line_enabled=True),
        users=users,
    )

    assert notifier.build_status_messages(order(OrderStatus.PENDING)) == []

    confirmed = order(OrderStatus.CONFIRMED)
    messages = notifier.build_status_messages(confirmed)
    recipient = await notifier.resolve_recipient(confirmed)

    users.get_line_user_id.assert_awaited_once_with(confirmed.user_id)
    assert recipient == "line-recipient"
    assert messages[0]["type"] == "text"
    assert notifier.STATUS_MESSAGES[OrderStatus.CONFIRMED] in messages[0]["text"]


@pytest.mark.asyncio
async def test_line_notifier_returns_no_recipient_when_line_is_disabled() -> None:
    users = AsyncMock()
    notifier = LineOrderStatusNotifier(
        settings=SimpleNamespace(line_enabled=False),
        users=users,
    )

    assert await notifier.resolve_recipient(order(OrderStatus.CONFIRMED)) is None
    users.get_line_user_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatcher_publishes_committed_update_to_staff_subscribers() -> None:
    broker = OrderEventBroker(queue_size=10)
    dispatcher = OrderUpdateDispatcher(broker=broker)
    completed = order(OrderStatus.COMPLETED)

    async with broker.subscribe() as queue:
        await dispatcher.publish(completed)
        event = queue.get_nowait()

    assert event.name == "order.updated"
    assert event.order.id == completed.id


class _PubSub:
    def __init__(self, messages: list[str]) -> None:
        self.messages = list(messages)
        self.channel: str | None = None
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.channel = channel

    async def get_message(
        self,
        ignore_subscribe_messages: bool = False,
        **kwargs: float,
    ) -> dict[str, str] | None:
        del ignore_subscribe_messages
        if self.messages:
            return {"type": "message", "data": self.messages.pop(0)}
        await asyncio.sleep(float(kwargs.get("timeout", 0.0)))
        return None

    async def aclose(self) -> None:
        self.closed = True


class _RecordingRedis:
    def __init__(self, messages: list[str] | None = None) -> None:
        self.published: list[tuple[str, str]] = []
        self.pubsub_client = _PubSub(messages or [])

    def pubsub(self) -> _PubSub:
        return self.pubsub_client

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


class _FailingRedis:
    async def publish(self, channel: str, message: str) -> int:
        del channel, message
        raise RedisError("redis down")


@pytest.mark.asyncio
async def test_worker_publish_reaches_api_sse_subscribers_through_redis() -> None:
    sample = order(OrderStatus.PREPARING)
    redis = _RecordingRedis()
    publisher = OrderUpdateDispatcher(redis=redis)
    broker = OrderEventBroker(queue_size=4)
    relay = OrderEventRelay(redis=redis, broker=broker)

    await publisher.publish(sample)
    channel, payload = redis.published[0]
    assert channel == ORDER_EVENTS_CHANNEL
    redis.pubsub_client.messages.append(payload)

    async with broker.subscribe() as queue:
        await relay.start()
        event = await asyncio.wait_for(queue.get(), timeout=1)
    await relay.stop()

    assert redis.pubsub_client.channel == ORDER_EVENTS_CHANNEL
    assert redis.pubsub_client.closed is True
    assert event.name == "order.updated"
    assert event.order.id == sample.id
    assert event.order.status is OrderStatus.PREPARING


@pytest.mark.asyncio
async def test_redis_publish_does_not_double_deliver_to_local_subscribers() -> None:
    sample = order()
    redis = _RecordingRedis()
    broker = OrderEventBroker(queue_size=4)
    dispatcher = OrderUpdateDispatcher(broker=broker, redis=redis)

    async with broker.subscribe() as queue:
        await dispatcher.publish(sample)
        assert queue.empty()
        deliver_order_event(broker, redis.published[0][1])
        event = queue.get_nowait()

    assert event.order.id == sample.id


@pytest.mark.asyncio
async def test_invalid_order_event_payload_is_ignored() -> None:
    broker = OrderEventBroker(queue_size=2)
    sample = order()

    async with broker.subscribe() as queue:
        deliver_order_event(broker, "not-json")
        deliver_order_event(broker, serialize_order_event(sample))
        event = queue.get_nowait()

    assert event.order.id == sample.id
    assert queue.empty()


@pytest.mark.asyncio
async def test_redis_outage_falls_back_to_local_sse_subscribers() -> None:
    sample = order(OrderStatus.READY)
    broker = OrderEventBroker(queue_size=2)
    dispatcher = OrderUpdateDispatcher(broker=broker, redis=_FailingRedis())

    async with broker.subscribe() as queue:
        await dispatcher.publish(sample)
        event = queue.get_nowait()

    assert event.order.id == sample.id
