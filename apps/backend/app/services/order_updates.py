from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError

from app.core.config import Settings
from app.domain.common import utc_now
from app.domain.orders import OrderResponse, OrderStatus
from app.services.users import UserService

logger = logging.getLogger(__name__)

# One channel shared by the API, the Taskiq worker, and the outbox dispatcher.
ORDER_EVENTS_CHANNEL = "hiwkaw:order-events"


@dataclass(frozen=True, slots=True)
class OrderEvent:
    id: str
    name: str
    order: OrderResponse


class OrderEventBroker:
    """Bounded in-process fan-out for authenticated staff SSE subscribers."""

    def __init__(self, *, queue_size: int) -> None:
        self.queue_size = queue_size
        self._subscribers: set[asyncio.Queue[OrderEvent]] = set()

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[OrderEvent]]:
        queue: asyncio.Queue[OrderEvent] = asyncio.Queue(maxsize=self.queue_size)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def publish(self, order: OrderResponse) -> None:
        event = OrderEvent(
            id=uuid4().hex,
            name="order.updated",
            order=order,
        )
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)


class LineOrderStatusNotifier:
    """Decides which committed order changes deserve a LINE message, and what it says.

    Delivery itself is not done here. The ``order.update_status`` task enqueues
    ``line.push`` with the messages this class builds, so a LINE outage becomes a
    retryable job instead of a lost notification.
    """

    NOTIFIABLE_STATUSES = frozenset(
        {
            OrderStatus.CONFIRMED,
            OrderStatus.PREPARING,
            OrderStatus.READY,
            OrderStatus.COMPLETED,
            OrderStatus.CANCELLED,
        }
    )
    STATUS_MESSAGES = {
        OrderStatus.CONFIRMED: "ร้านยืนยันออเดอร์แล้ว",
        OrderStatus.PREPARING: "ร้านกำลังเตรียมออเดอร์",
        OrderStatus.READY: "ออเดอร์พร้อมรับแล้ว",
        OrderStatus.COMPLETED: "ออเดอร์เสร็จสมบูรณ์แล้ว",
        OrderStatus.CANCELLED: "ออเดอร์ถูกยกเลิกแล้ว",
    }
    CREATED_MESSAGE = "รับออเดอร์แล้ว กำลังรอร้านยืนยัน"

    def __init__(
        self,
        *,
        settings: Settings,
        users: UserService,
    ) -> None:
        self.settings = settings
        self.users = users

    @staticmethod
    def _reference(order: OrderResponse) -> str:
        return f"Order #{order.id[-8:].upper()}"

    async def resolve_recipient(self, order: OrderResponse) -> str | None:
        """Return the customer's LINE identity, from trusted server state only."""
        return await self.resolve_recipient_for_user(order.user_id)

    async def resolve_recipient_for_user(self, user_id: str) -> str | None:
        """Resolve a customer's LINE identity from trusted server state."""
        if not self.settings.line_enabled:
            return None
        return await self.users.get_line_user_id(user_id)

    def build_status_messages(self, order: OrderResponse) -> list[dict[str, Any]]:
        return self.build_status_messages_for_snapshot(
            order_id=order.id,
            status=order.status.value,
        )

    def build_status_messages_for_snapshot(
        self,
        *,
        order_id: str,
        status: str,
    ) -> list[dict[str, Any]]:
        order_status = OrderStatus(status)
        if order_status not in self.NOTIFIABLE_STATUSES:
            return []
        headline = self.STATUS_MESSAGES[order_status]
        reference = f"Order #{order_id[-8:].upper()}"
        return [{"type": "text", "text": f"{headline}\n{reference}"}]

    def build_created_messages(self, order: OrderResponse) -> list[dict[str, Any]]:
        return [{"type": "text", "text": f"{self.CREATED_MESSAGE}\n{self._reference(order)}"}]


def serialize_order_event(order: OrderResponse) -> str:
    """Encode a committed order for the Redis live-queue channel."""

    return json.dumps(
        {"name": "order.updated", "order": order.model_dump(mode="json")},
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def _aclose(pubsub: PubSub) -> None:
    # redis-py does not annotate PubSub.aclose.
    closer: Any = pubsub.aclose
    await closer()


def deliver_order_event(broker: OrderEventBroker, payload: str) -> None:
    """Fan one Redis payload out to the API process's SSE subscribers."""

    try:
        body = json.loads(payload)
        order = OrderResponse.model_validate(body["order"])
    except (KeyError, TypeError, ValueError):
        logger.warning("order_event_payload_ignored")
        return
    broker.publish(order)


class OrderUpdateDispatcher:
    """Publishes committed order changes onto Redis.

    Staff SSE clients are attached to the API process only. Orders created or
    updated in that process, in the Taskiq worker (including the LINE webhook
    path), or by a task the outbox dispatcher enqueued all publish here. The
    API relay subscribes and fans the message out locally. A Redis outage falls
    back to the in-process broker when this process has one, so an API-originated
    update is not dropped while the relay is down.
    """

    def __init__(
        self,
        *,
        broker: OrderEventBroker | None = None,
        redis: Redis | None = None,
    ) -> None:
        self.broker = broker
        self.redis = redis

    async def publish(self, order: OrderResponse) -> None:
        if self.redis is not None:
            try:
                await self.redis.publish(
                    ORDER_EVENTS_CHANNEL,
                    serialize_order_event(order),
                )
            except RedisError:
                logger.exception(
                    "order_event_publish_failed",
                    extra={"order_id": order.id},
                )
            else:
                return
        if self.broker is not None:
            self.broker.publish(order)


class OrderEventRelay:
    """API-side subscriber that copies Redis order events onto the SSE broker."""

    def __init__(self, *, redis: Redis, broker: OrderEventBroker) -> None:
        self.redis = redis
        self.broker = broker
        self._pubsub: PubSub | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        pubsub = self.redis.pubsub()
        try:
            await pubsub.subscribe(ORDER_EVENTS_CHANNEL)
        except BaseException:
            await _aclose(pubsub)
            raise
        self._pubsub = pubsub
        self._task = asyncio.create_task(self._listen(), name="order-event-relay")

    async def _listen(self) -> None:
        pubsub = self._pubsub
        if pubsub is None:
            return
        try:
            while True:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True,
                    timeout=1.0,
                )
                if not message or message.get("type") != "message":
                    continue
                raw = message.get("data")
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                if isinstance(raw, str):
                    deliver_order_event(self.broker, raw)
        except asyncio.CancelledError:
            raise
        except RedisError:
            logger.exception("order_event_relay_stopped")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        pubsub = self._pubsub
        self._pubsub = None
        if pubsub is not None:
            await _aclose(pubsub)


def heartbeat_payload() -> dict[str, str]:
    return {"timestamp": utc_now().isoformat()}
