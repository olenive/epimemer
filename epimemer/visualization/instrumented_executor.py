"""Publish a pipeline's topology, firings, markings and outcome.

Petritype calls its observers synchronously at each change, including each
launch and landing in a concurrent run. Snapshot the marking there and start
delivery immediately so the hub sees a working transition before its body
starts. The net's own event log remains available to its caller.
"""

import asyncio
import time

from petritype import (
    ExecutionMode,
    Failed,
    Landed,
    Launched,
    Net,
    NetOperations,
    RunContext,
    Runner,
    TransitionFailedError,
)

from epimemer.visualization.event_bus import InProcessEventBus
from epimemer.visualization.events import (
    PipelineCompleted,
    PipelineFailed,
    PipelineStarted,
    PipelineTopologyEdge,
    TokensUpdated,
    TransitionCompleted,
    TransitionFired,
)


def _topology_edges(graph: Net) -> list[PipelineTopologyEdge]:
    return [
        *(
            PipelineTopologyEdge(source=arc.place, target=transition.name, label=arc.name)
            for transition in graph.transitions
            for arc in transition.inputs
        ),
        *(
            PipelineTopologyEdge(source=transition.name, target=arc.place)
            for transition in graph.transitions
            for arc in transition.outputs
        ),
    ]


def _marking(graph: Net, pipeline_name: str) -> TokensUpdated:
    return TokensUpdated(
        pipeline_name=pipeline_name,
        place_token_counts={place.name: len(place.tokens) for place in graph.places},
    )


def _launch(graph: Net, pipeline_name: str, name: str) -> TransitionFired:
    transition = graph.transition_named(name)
    if transition is None:
        raise LookupError(f"Transition {name!r} not found in pipeline {pipeline_name!r}")
    return TransitionFired(
        pipeline_name=pipeline_name,
        transition_name=name,
        input_places=list(dict.fromkeys(arc.place for arc in transition.inputs)),
    )


async def execute_with_events(
    graph: Net,
    bus: InProcessEventBus,
    pipeline_name: str,
    *,
    mode: ExecutionMode = ExecutionMode.SEQUENTIAL,
) -> tuple[Net, int]:
    """Run to quiescence and report every firing, even those beside a failure."""
    started_at = time.monotonic()
    landed = 0
    failure: Failed | None = None
    cancelled_failure: Failed | None = None

    def observe(event, _path, net: Net) -> None:
        nonlocal landed, failure, cancelled_failure
        if isinstance(event, Launched):
            if bus.has_subscribers:
                publish(_launch(net, pipeline_name, event.transition))
        elif isinstance(event, Landed):
            landed += 1
            if bus.has_subscribers:
                publish(
                    TransitionCompleted(
                        pipeline_name=pipeline_name,
                        transition_name=event.transition,
                        output_places=list(dict.fromkeys(token.place for token in event.produced)),
                        duration_ms=event.duration_ms,
                    )
                )
        elif isinstance(event, Failed):
            # The runner raises the first failure after settling its other firings.
            if event.kind == "cancelled":
                if cancelled_failure is None:
                    cancelled_failure = event
            elif failure is None:
                failure = event
        else:
            return
        if bus.has_subscribers:
            publish(_marking(graph, pipeline_name))

    try:
        if bus.has_subscribers:
            await bus.publish(
                PipelineStarted(
                    pipeline_name=pipeline_name,
                    place_names=[place.name for place in graph.places],
                    transition_names=[transition.name for transition in graph.transitions],
                    edges=_topology_edges(graph),
                )
            )
            await bus.publish(_marking(graph, pipeline_name))
            # A run also lands any firings that were launched before it started.
            for flight in NetOperations.firings_in_flight(graph):
                await bus.publish(_launch(graph, pipeline_name, flight.transition))

        async with bus.ordered_publisher() as publish:
            observation = NetOperations.observe(graph, observe)
            try:
                summary = await Runner.run(RunContext(net=graph, mode=mode))
            finally:
                NetOperations.unobserve(graph, observation)
    except (Exception, asyncio.CancelledError) as exc:
        if bus.has_subscribers:
            if isinstance(exc, TransitionFailedError):
                matched = (
                    failure
                    if failure is not None and failure.transition == exc.transition_name
                    else None
                )
                error = (
                    matched.error
                    if matched is not None
                    else (str(exc.__cause__) if exc.__cause__ is not None else str(exc))
                )
                transition_name: str | None = exc.transition_name
            elif isinstance(exc, asyncio.CancelledError):
                error = str(exc) or type(exc).__name__
                transition_name = (
                    cancelled_failure.transition if cancelled_failure is not None else None
                )
            else:
                error = str(exc) or type(exc).__name__
                transition_name = None
            await bus.publish(
                PipelineFailed(
                    pipeline_name=pipeline_name,
                    error=error,
                    transition_name=transition_name,
                    transitions_fired=landed,
                    duration_ms=(time.monotonic() - started_at) * 1000,
                )
            )
        raise

    if bus.has_subscribers:
        await bus.publish(
            PipelineCompleted(
                pipeline_name=pipeline_name,
                transitions_fired=summary.counts.landed,
                duration_ms=(time.monotonic() - started_at) * 1000,
            )
        )
    return graph, summary.counts.landed
