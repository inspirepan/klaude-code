from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextvars import Context, ContextVar, copy_context
from uuid import uuid4
from weakref import WeakValueDictionary

from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events

_CURRENT_OPERATION_ID: ContextVar[str | None] = ContextVar("klaude_event_operation_id", default=None)
_CURRENT_TASK_ID: ContextVar[str | None] = ContextVar("klaude_event_task_id", default=None)
_CURRENT_CAUSATION_ID: ContextVar[str | None] = ContextVar("klaude_event_causation_id", default=None)

type EnvelopePublishHook = Callable[[events.EventEnvelope], Awaitable[None]]


def current_operation_id() -> str | None:
    return _CURRENT_OPERATION_ID.get()


@contextlib.contextmanager
def event_publish_context(
    *,
    operation_id: str | None = None,
    task_id: str | None = None,
    causation_id: str | None = None,
):
    operation_token = _CURRENT_OPERATION_ID.set(
        operation_id if operation_id is not None else _CURRENT_OPERATION_ID.get()
    )
    task_token = _CURRENT_TASK_ID.set(task_id if task_id is not None else _CURRENT_TASK_ID.get())
    causation_token = _CURRENT_CAUSATION_ID.set(
        causation_id if causation_id is not None else _CURRENT_CAUSATION_ID.get()
    )
    try:
        yield
    finally:
        _CURRENT_CAUSATION_ID.reset(causation_token)
        _CURRENT_TASK_ID.reset(task_token)
        _CURRENT_OPERATION_ID.reset(operation_token)


def _clear_event_attribution() -> None:
    _CURRENT_OPERATION_ID.set(None)
    _CURRENT_TASK_ID.set(None)
    _CURRENT_CAUSATION_ID.set(None)


@contextlib.contextmanager
def detached_event_context():
    """Publish without inheriting the caller's operation/task attribution.

    Work done for another session (a peer delivery runs inside the sender's
    turn) must not be stamped with the sender's IDs: clients follow task IDs,
    so a borrowed one streams the sender's turn into the recipient's view.
    """
    tokens = (
        _CURRENT_OPERATION_ID.set(None),
        _CURRENT_TASK_ID.set(None),
        _CURRENT_CAUSATION_ID.set(None),
    )
    try:
        yield
    finally:
        _CURRENT_CAUSATION_ID.reset(tokens[2])
        _CURRENT_TASK_ID.reset(tokens[1])
        _CURRENT_OPERATION_ID.reset(tokens[0])


def detached_context() -> Context:
    """A copy of the current context without event attribution, for `create_task(context=...)`."""
    context = copy_context()
    context.run(_clear_event_attribution)
    return context


class _SubscriptionIterator[T]:
    def __init__(self, subscription: EventSubscription, items: AsyncGenerator[T]) -> None:
        self._subscription = subscription
        self._items = items

    def __aiter__(self) -> _SubscriptionIterator[T]:
        return self

    async def __anext__(self) -> T:
        return await anext(self._items)

    async def aclose(self) -> None:
        await self._items.aclose()
        await self._subscription.close()


class EventSubscription:
    def __init__(
        self,
        *,
        bus: EnvelopeBus,
        subscriber_id: str,
        session_id: str | None,
        queue: asyncio.Queue[events.EventEnvelope],
    ) -> None:
        self._bus = bus
        self._subscriber_id = subscriber_id
        self._session_id = session_id
        self._queue = queue

    def __aiter__(self) -> _SubscriptionIterator[events.EventEnvelope]:
        return _SubscriptionIterator(self, self._iter_envelopes())

    async def _iter_envelopes(self) -> AsyncGenerator[events.EventEnvelope]:
        try:
            while True:
                try:
                    item = await self._queue.get()
                except asyncio.QueueShutDown:
                    return
                try:
                    yield item
                finally:
                    self._queue.task_done()
        finally:
            await self.close()

    def iter_events(self) -> _SubscriptionIterator[events.Event]:
        return _SubscriptionIterator(self, self._iter_events())

    async def _iter_events(self) -> AsyncGenerator[events.Event]:
        async with contextlib.aclosing(self._iter_envelopes()) as envelopes:
            async for envelope in envelopes:
                yield envelope.event

    async def close(self) -> None:
        await self._bus.detach(self._subscriber_id)
        self._queue.shutdown(immediate=True)

    async def wait_for_drain(self) -> None:
        await self._queue.join()


class EnvelopeBus:
    def __init__(self, *, subscriber_queue_maxsize: int = 1024) -> None:
        self._subscriber_queue_maxsize = subscriber_queue_maxsize
        self._subscribers: dict[str, EventSubscription] = {}
        self._overflowed_subscribers: WeakValueDictionary[str, EventSubscription] = WeakValueDictionary()

    async def publish_envelope(self, envelope: events.EventEnvelope) -> None:
        log_debug(
            f"[{envelope.session_id}] publish [{envelope.event_type}] seq={envelope.event_seq}",
            debug_type=DebugType.EVENT_BUS,
        )

        overflowed_ids: list[str] = []
        for subscriber_id, subscriber in list(self._subscribers.items()):
            if subscriber._session_id is not None and subscriber._session_id != envelope.session_id:
                continue
            if subscriber._queue.qsize() >= self._subscriber_queue_maxsize:
                overflowed_ids.append(subscriber_id)
            else:
                subscriber._queue.put_nowait(envelope)

        if overflowed_ids:
            log_debug(
                f"[{envelope.session_id}] overflow: disconnecting {len(overflowed_ids)} subscriber(s)",
                debug_type=DebugType.EVENT_BUS,
            )
        for subscriber_id in overflowed_ids:
            # Let the consumer finish processing already-queued events.
            subscriber = self._subscribers.pop(subscriber_id)
            self._overflowed_subscribers[subscriber_id] = subscriber
            subscriber._queue.shutdown()

    def subscribe(self, session_id: str | None) -> EventSubscription:
        subscriber_id = uuid4().hex
        queue: asyncio.Queue[events.EventEnvelope] = asyncio.Queue(maxsize=self._subscriber_queue_maxsize)
        subscription = EventSubscription(
            bus=self,
            subscriber_id=subscriber_id,
            session_id=session_id,
            queue=queue,
        )
        self._subscribers[subscriber_id] = subscription
        log_debug(
            f"[{session_id or '*'}] subscribe sid={subscriber_id[:8]}",
            debug_type=DebugType.EVENT_BUS,
        )
        return subscription

    async def unsubscribe(self, subscriber_id: str) -> None:
        subscriber = self._subscribers.get(subscriber_id) or self._overflowed_subscribers.get(subscriber_id)
        if subscriber is not None:
            await subscriber.close()

    async def detach(self, subscriber_id: str) -> None:
        self._subscribers.pop(subscriber_id, None)
        self._overflowed_subscribers.pop(subscriber_id, None)


class EventBus:
    def __init__(
        self,
        *,
        subscriber_queue_maxsize: int = 1024,
        publish_hook: EnvelopePublishHook | None = None,
    ) -> None:
        self._envelope_bus = EnvelopeBus(subscriber_queue_maxsize=subscriber_queue_maxsize)
        self._publish_hook = publish_hook
        self._session_event_seq: dict[str, int] = {}

    async def publish(
        self,
        event: events.Event,
        *,
        operation_id: str | None = None,
        task_id: str | None = None,
        causation_id: str | None = None,
    ) -> None:
        resolved_operation_id = operation_id if operation_id is not None else _CURRENT_OPERATION_ID.get()
        resolved_task_id = task_id if task_id is not None else _CURRENT_TASK_ID.get()
        resolved_causation_id = causation_id if causation_id is not None else _CURRENT_CAUSATION_ID.get()
        event_type = events.event_type_name(event)
        envelope = events.EventEnvelope(
            event_id=uuid4().hex,
            event_seq=self._next_event_seq(event.session_id),
            session_id=event.session_id,
            operation_id=resolved_operation_id,
            task_id=resolved_task_id,
            causation_id=resolved_causation_id,
            event_type=event_type,
            durability=events.event_durability(event_type),
            timestamp=event.timestamp,
            event=event,
        )
        await self.publish_envelope(envelope)

    async def publish_envelope(self, envelope: events.EventEnvelope, *, mirror: bool = True) -> None:
        await self._envelope_bus.publish_envelope(envelope)
        if not mirror or self._publish_hook is None:
            return
        await self._publish_hook(envelope)

    def subscribe(self, session_id: str | None) -> EventSubscription:
        return self._envelope_bus.subscribe(session_id)

    async def unsubscribe(self, subscriber_id: str) -> None:
        await self._envelope_bus.unsubscribe(subscriber_id)

    async def detach(self, subscriber_id: str) -> None:
        await self._envelope_bus.detach(subscriber_id)

    def _next_event_seq(self, session_id: str) -> int:
        next_seq = self._session_event_seq.get(session_id, 0) + 1
        self._session_event_seq[session_id] = next_seq
        return next_seq
