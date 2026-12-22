"""Async event bus for decoupled publish/subscribe.

The EventBus is the single integration point between producers (storage backend,
pipeline executor) and consumers (WebSocket relay, loggers, visualization widgets).

Producers call publish(). Consumers call subscribe() with an event type filter.
Neither side knows about the other — they only share the event types.

Usage:
    bus = create_event_bus()

    # Consumer subscribes
    unsubscribe = bus.subscribe(NodeStored, handler=my_handler)

    # Producer publishes
    await bus.publish(NodeStored(node_id="abc", ...))

    # Consumer unsubscribes when done
    unsubscribe()
"""

import asyncio
import logging
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from contextvars import Context
from typing import Any, Protocol

from epimemer.visualization.events import Event, EventCategory

logger = logging.getLogger(__name__)


# --- Protocol (the contract) ---


class EventSubscriber(Protocol):
    """Callable that receives an event. Can be sync or async."""

    async def __call__(self, event: Event) -> None: ...


Unsubscribe = Any  # Callable[[], None] — returns a function to remove the subscription


class EventBusProtocol(Protocol):
    """Protocol for event bus implementations.

    This is the interface that producers and consumers depend on.
    The implementation can be swapped (in-process, Redis, etc.)
    without changing either side.
    """

    async def publish(self, event: Event) -> None:
        """Publish an event to all matching subscribers."""
        ...

    def subscribe(
        self,
        event_type: type[Event] | None = None,
        *,
        category: EventCategory | None = None,
        handler: EventSubscriber | None = None,
    ) -> Unsubscribe:
        """Subscribe to events, filtered by type and/or category.

        Args:
            event_type: Only receive events of this exact type (or subclasses).
                None means all types.
            category: Only receive events in this category (graph or pipeline).
                None means all categories.
            handler: The async callable to invoke for each matching event.

        Returns:
            A callable that, when called, removes this subscription.
        """
        ...

    def next_action_id(self) -> str:
        """The next place in this bus's numbering of acts and warnings."""
        ...


# --- In-process implementation ---


class _Subscription:
    """A single subscription with its filter criteria."""

    __slots__ = ("event_type", "category", "handler")

    def __init__(
        self,
        handler: EventSubscriber,
        event_type: type[Event] | None,
        category: EventCategory | None,
    ):
        self.handler = handler
        self.event_type = event_type
        self.category = category

    def matches(self, event: Event) -> bool:
        if self.event_type is not None and not isinstance(event, self.event_type):
            return False
        if self.category is not None and event.category != self.category:
            return False
        return True


class InProcessEventBus:
    """In-process async event bus.

    Subscribers receive events concurrently. A synchronous producer can use
    ordered_publisher to keep deliveries in order for each subscriber.
    Subscriber errors are logged but do not propagate to publishers
    or other subscribers.
    """

    def __init__(self) -> None:
        self._subscriptions: dict[int, _Subscription] = {}
        self._next_id = 0
        self._category_index: dict[EventCategory, set[int]] = defaultdict(set)
        self._type_index: dict[type[Event], set[int]] = defaultdict(set)
        self._global_ids: set[int] = set()
        self._actions_numbered = 0

    def next_action_id(self) -> str:
        """The next `action_id` for an act or a warning published on this bus.

        One numbering for both, because the hub's ring replays them in this
        order and the log deduplicates by it (EVENT_LOG.md §4.1). It lives on
        the bus because the bus is the session's: each server lifespan creates
        one, so two sessions in one process cannot share a count. Zero-padded
        to twelve digits so the string order a JSON consumer sorts by is the
        numeric one.
        """
        self._actions_numbered += 1
        return f"{self._actions_numbered:012d}"

    @property
    def has_subscribers(self) -> bool:
        """Whether any subscriber is currently registered on this bus."""
        return bool(self._subscriptions)

    def _matching(self, event: Event) -> Iterator[tuple[int, EventSubscriber]]:
        if not self._subscriptions:
            return
        # Gather candidate subscription IDs from indexes.
        candidate_ids: set[int] = set(self._global_ids)
        cat_ids = self._category_index.get(event.category)
        if cat_ids:
            candidate_ids.update(cat_ids)
        for cls in type(event).__mro__:
            type_ids = self._type_index.get(cls)
            if type_ids:
                candidate_ids.update(type_ids)

        for sub_id in candidate_ids:
            sub = self._subscriptions.get(sub_id)
            if sub is not None and sub.matches(event):
                yield sub_id, sub.handler

    async def publish(self, event: Event) -> None:
        """Publish an event to all matching subscribers concurrently."""
        if not self._subscriptions:
            return
        tasks = [self._safe_call(handler, event) for _, handler in self._matching(event)]
        if tasks:
            await asyncio.gather(*tasks)

    def publish_nowait(self, event: Event) -> None:
        """Start delivery now without waiting on a subscriber after a commit."""
        if not self._subscriptions:
            return
        for sub_id, handler in list(self._matching(event)):
            if sub_id not in self._subscriptions:
                continue
            # Run synchronous subscribers immediately. A task that outlives this
            # call must not inherit the caller's turn over the active graph.
            task = asyncio.create_task(
                self._safe_call(handler, event), eager_start=True, context=Context()
            )
            if not task.done():
                # The timer holds a reference until delivery ends or times out.
                timer = asyncio.get_running_loop().call_later(1.0, task.cancel)
                task.add_done_callback(lambda _, handle=timer: handle.cancel())

    @asynccontextmanager
    async def ordered_publisher(self) -> AsyncIterator[Callable[[Event], None]]:
        """Publish from a synchronous callback on the event loop.

        Start each idle subscriber immediately. A subscriber that awaits I/O
        gets later events in order without holding up the other subscribers.
        Drain outstanding deliveries on completion or failure. Cancellation
        also cancels the workers so a blocked subscriber cannot hold up shutdown.
        """
        queues: dict[int, deque[Event]] = defaultdict(deque)
        workers: dict[int, asyncio.Task[None]] = {}
        active: set[int] = set()

        async def drain(sub_id: int, handler: EventSubscriber, queue: deque[Event]) -> None:
            try:
                while queue:
                    event = queue.popleft()
                    if sub_id not in self._subscriptions:
                        queue.clear()
                        return
                    await self._safe_call(handler, event)
            finally:
                active.discard(sub_id)

        def publish(event: Event) -> None:
            if not self._subscriptions:
                return
            for sub_id, handler in list(self._matching(event)):
                if sub_id not in self._subscriptions:
                    continue
                queue = queues[sub_id]
                queue.append(event)
                if sub_id not in active:
                    active.add(sub_id)
                    task = asyncio.create_task(
                        drain(sub_id, handler, queue),
                        eager_start=True,
                        context=Context(),
                    )
                    if not task.done():
                        workers[sub_id] = task

        try:
            yield publish
        except asyncio.CancelledError:
            for worker in workers.values():
                worker.cancel()
            raise
        finally:
            if workers:
                await asyncio.gather(*workers.values(), return_exceptions=True)

    def subscribe(
        self,
        event_type: type[Event] | None = None,
        *,
        category: EventCategory | None = None,
        handler: EventSubscriber | None = None,
    ) -> Unsubscribe:
        """Subscribe to events matching the given filters.

        Returns a callable that removes this subscription.
        """
        if handler is None:
            raise ValueError("handler is required")

        sub_id = self._next_id
        self._next_id += 1

        sub = _Subscription(handler=handler, event_type=event_type, category=category)
        self._subscriptions[sub_id] = sub

        # Index for fast lookup
        if event_type is None and category is None:
            self._global_ids.add(sub_id)
        if category is not None:
            self._category_index[category].add(sub_id)
        if event_type is not None:
            self._type_index[event_type].add(sub_id)

        def unsubscribe() -> None:
            self._subscriptions.pop(sub_id, None)
            self._global_ids.discard(sub_id)
            if category is not None:
                self._category_index[category].discard(sub_id)
            if event_type is not None:
                self._type_index[event_type].discard(sub_id)

        return unsubscribe

    @staticmethod
    async def _safe_call(handler: EventSubscriber, event: Event) -> None:
        try:
            result = handler(event)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception(
                "Event handler %s failed for %s",
                getattr(handler, "__name__", handler),
                type(event).__name__,
            )


def create_event_bus() -> InProcessEventBus:
    """Create an in-process event bus.

    This is the default for single-process deployments. For distributed
    setups, swap in an implementation backed by Redis pub/sub or similar.
    """
    return InProcessEventBus()
