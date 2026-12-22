"""Tests for pipeline events from Petritype's per-firing notifications."""

import asyncio

import pytest
from petritype import Arcs, ExecutionMode, FiringCounts, Net, NetOperations, Place, Transition

from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import (
    Event,
    PipelineCompleted,
    PipelineFailed,
    PipelineStarted,
    TokensUpdated,
    TransitionCompleted,
    TransitionFired,
)
from epimemer.visualization.instrumented_executor import execute_with_events


def _double(x: int) -> int:
    return x * 2


def _transition(name, body, source, target) -> Transition:
    return Transition(
        name, body, inputs=[Arcs.take("x", source)], outputs=[Arcs.output("result", target)]
    )


def _build_simple_graph() -> Net:
    """A trivial Petri net: [Input] → double → [Output]."""
    return NetOperations.build(
        [
            Place("Input", int, [5]),
            Place("Output", int),
            _transition("double", _double, "Input", "Output"),
        ]
    )


@pytest.mark.asyncio
async def test_emits_pipeline_lifecycle_events():
    bus = create_event_bus()
    events: list[Event] = []
    bus.subscribe(handler=lambda e: events.append(e))

    graph = _build_simple_graph()
    result_graph, total = await execute_with_events(graph, bus, "test-pipeline")

    assert total == 1

    # Check output token
    output_place = next(p for p in result_graph.places if p.name == "Output")
    assert output_place.tokens == [10]

    # Initial marking; the launch, with the input consumed and the output not
    # yet deposited; the completion and the marking after it.
    assert [e.event_type for e in events] == [
        "pipeline_started",
        "tokens_updated",
        "transition_fired",
        "tokens_updated",
        "transition_completed",
        "tokens_updated",
        "pipeline_completed",
    ]


@pytest.mark.asyncio
async def test_pipeline_started_includes_topology():
    bus = create_event_bus()
    started_events: list[PipelineStarted] = []
    bus.subscribe(PipelineStarted, handler=lambda e: started_events.append(e))

    graph = _build_simple_graph()
    await execute_with_events(graph, bus, "topo-test")

    assert len(started_events) == 1
    started = started_events[0]

    assert "Input" in started.place_names
    assert "Output" in started.place_names
    assert "double" in started.transition_names

    # Check edges
    assert [(e.source, e.target, e.label) for e in started.edges] == [
        ("Input", "double", "x"),
        ("double", "Output", None),
    ]


@pytest.mark.asyncio
async def test_pipeline_completed_reports_duration():
    bus = create_event_bus()
    completed: list[PipelineCompleted] = []
    bus.subscribe(PipelineCompleted, handler=lambda e: completed.append(e))

    graph = _build_simple_graph()
    await execute_with_events(graph, bus, "dur-test")

    assert len(completed) == 1
    assert completed[0].transitions_fired == 1
    assert completed[0].duration_ms >= 0


@pytest.mark.asyncio
async def test_token_counts_updated_after_each_step():
    bus = create_event_bus()
    token_events: list[TokensUpdated] = []
    bus.subscribe(TokensUpdated, handler=lambda e: token_events.append(e))

    graph = _build_simple_graph()
    await execute_with_events(graph, bus, "token-test")

    # Should have initial + after-step token updates
    assert len(token_events) >= 2

    # Initial: Input has 1 token, Output has 0
    initial = token_events[0]
    assert initial.place_token_counts["Input"] == 1
    assert initial.place_token_counts["Output"] == 0

    # Final: Input has 0, Output has 1
    final = token_events[-1]
    assert final.place_token_counts["Input"] == 0
    assert final.place_token_counts["Output"] == 1


# --- What the engine's records give the stream ---


async def _sleep_30ms(x: int) -> int:
    await asyncio.sleep(0.03)
    return x


async def _sleep_10ms(x: int) -> int:
    await asyncio.sleep(0.01)
    return x


async def _sleep_60ms(x: int) -> int:
    await asyncio.sleep(0.06)
    return x


def _raise(x: int) -> int:
    raise RuntimeError("transition body blew up")


def _route(a: int, b: int) -> int | str:
    return a + b


def _recorder(bus) -> list[Event]:
    events: list[Event] = []
    bus.subscribe(handler=lambda e: events.append(e))
    return events


def _durations(events: list[Event]) -> dict[str, float]:
    return {e.transition_name: e.duration_ms for e in events if isinstance(e, TransitionCompleted)}


@pytest.mark.asyncio
async def test_duration_is_the_body_wall_time():
    """[A] → double → [B] → sleep → [C]: only the second body takes time."""
    graph = NetOperations.build(
        [
            Place("A", int, [1]),
            Place("B", int),
            Place("C", int),
            _transition("double", _double, "A", "B"),
            _transition("sleep", _sleep_30ms, "B", "C"),
        ]
    )
    bus = create_event_bus()
    events = _recorder(bus)

    await execute_with_events(graph, bus, "durations")

    durations = _durations(events)
    assert durations["sleep"] >= 25
    assert durations["double"] < 15


@pytest.mark.asyncio
async def test_overlapping_bodies_each_report_their_own_duration():
    """Two branches run side by side in concurrent mode. The slow one's body
    spans the fast one's completion, so the time between two notifications
    would cut it short; the engine's measurement does not."""
    graph = NetOperations.build(
        [
            Place("In", int, [1, 2]),
            Place("FastOut", int),
            Place("SlowOut", int),
            _transition("fast", _sleep_10ms, "In", "FastOut"),
            _transition("slow", _sleep_60ms, "In", "SlowOut"),
        ]
    )
    bus = create_event_bus()
    events = _recorder(bus)

    _graph, fired = await execute_with_events(graph, bus, "overlap", mode=ExecutionMode.CONCURRENT)

    assert fired == 2
    durations = _durations(events)
    assert durations["slow"] >= 55
    assert durations["fast"] < 55


def _route_graph() -> Net:
    """`route` reads two places and is wired to two outputs, of which an int
    result can land only in the int-typed one."""
    return NetOperations.build(
        [
            Place("Zeta", int, [1]),
            Place("Alpha", int, [2]),
            Place("Ints", int),
            Place("Words", str),
            Transition(
                "route",
                _route,
                inputs=[Arcs.take("a", "Zeta"), Arcs.take("b", "Alpha")],
                outputs=[
                    Arcs.output("number", "Ints", at_most=1),
                    Arcs.output("word", "Words", at_most=1),
                ],
            ),
        ]
    )


@pytest.mark.asyncio
async def test_inputs_are_declared_and_outputs_are_where_tokens_landed():
    """Inputs are the places the net declares for `route`, in argument order;
    outputs name only the place a token arrived in."""
    bus = create_event_bus()
    events = _recorder(bus)

    await execute_with_events(_route_graph(), bus, "places")

    [fired] = [e for e in events if isinstance(e, TransitionFired)]
    [completed] = [e for e in events if isinstance(e, TransitionCompleted)]
    assert fired.input_places == ["Zeta", "Alpha"]
    assert completed.output_places == ["Ints"]


@pytest.mark.asyncio
async def test_failure_names_the_raising_transition():
    """[A] → double → [B] → explode → [C]: one good firing, then a raising one."""
    graph = NetOperations.build(
        [
            Place("A", int, [1]),
            Place("B", int),
            Place("C", int),
            _transition("double", _double, "A", "B"),
            _transition("explode", _raise, "B", "C"),
        ]
    )
    bus = create_event_bus()
    events = _recorder(bus)

    with pytest.raises(RuntimeError):
        await execute_with_events(graph, bus, "failing")

    assert isinstance(events[-1], PipelineFailed)
    failed = events[-1]
    assert failed.transition_name == "explode"
    assert failed.transitions_fired == 1
    # The error is the body's own exception, not the engine's wrapper.
    assert "transition body blew up" in failed.error
    # `explode` was in flight before it raised: its tile showed it working,
    # then the pipeline failed naming it.
    assert [e.transition_name for e in events if isinstance(e, TransitionFired)] == [
        "double",
        "explode",
    ]


@pytest.mark.asyncio
async def test_concurrent_failure_reports_what_completed_beside_it():
    """The stream includes every landing, even when another transition fails
    in the same round. The count on `PipelineFailed` agrees with the stream."""
    width = 6
    components: list = [Place("In", int, list(range(width + 1)))]
    for i in range(width):
        components.extend(
            [
                Place(f"Out{i}", int),
                _transition(f"ok{i}", _double, "In", f"Out{i}"),
            ]
        )
    components.extend(
        [
            Place("Never", int),
            _transition("explode", _raise, "In", "Never"),
        ]
    )
    graph = NetOperations.build(components)
    bus = create_event_bus()
    events = _recorder(bus)

    with pytest.raises(RuntimeError):
        await execute_with_events(graph, bus, "fan", mode=ExecutionMode.CONCURRENT)

    failed = events[-1]
    assert isinstance(failed, PipelineFailed)
    assert failed.transition_name == "explode"
    completed = [e for e in events if isinstance(e, TransitionCompleted)]
    assert len(completed) == failed.transitions_fired
    assert FiringCounts.of_net(graph).landed == failed.transitions_fired
    # A failure must not cause a second launch announcement.
    fired = [e.transition_name for e in events if isinstance(e, TransitionFired)]
    assert len(fired) == len(set(fired))


# --- When the stream says a transition is working ---


def _single_transition_graph(body, tokens: list[int]) -> Net:
    """[In] → work → [Out], with `body` as the transition."""
    return NetOperations.build(
        [
            Place("In", int, tokens),
            Place("Out", int),
            _transition("work", body, "In", "Out"),
        ]
    )


def _position(events: list, kind: type[Event]) -> int:
    [index] = [i for i, e in enumerate(events) if isinstance(e, kind)]
    return index


@pytest.mark.asyncio
async def test_fired_is_published_before_the_body_runs_in_sequential_mode():
    """The launch notification comes before the body starts, so a subscriber
    has the `TransitionFired` while the transition is still to run."""
    bus = create_event_bus()
    events: list = _recorder(bus)

    def body(x: int) -> int:
        events.append("body ran")
        return x

    await execute_with_events(_single_transition_graph(body, [1]), bus, "launch")

    body_ran = events.index("body ran")
    assert _position(events, TransitionFired) < body_ran < _position(events, TransitionCompleted)


@pytest.mark.asyncio
async def test_fired_is_published_while_the_body_runs_in_concurrent_mode():
    """Subscribers see an I/O-bound transition at work in concurrent mode."""
    bus = create_event_bus()
    events: list = _recorder(bus)

    async def body(x: int) -> int:
        await asyncio.sleep(0.01)
        events.append("body worked")
        return x

    await execute_with_events(
        _single_transition_graph(body, [1]), bus, "launch", mode=ExecutionMode.CONCURRENT
    )

    body_worked = events.index("body worked")
    assert _position(events, TransitionFired) < body_worked < _position(events, TransitionCompleted)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [ExecutionMode.SEQUENTIAL, ExecutionMode.CONCURRENT])
async def test_a_transition_firing_once_per_token_alternates_fired_and_completed(mode):
    """Three tokens in one place and one transition that takes one at a time,
    the shape of edge creation: each firing is announced once, at launch, and
    completed before the next is announced."""
    bus = create_event_bus()
    events = _recorder(bus)

    await execute_with_events(
        _single_transition_graph(_double, [1, 2, 3]), bus, "per-token", mode=mode
    )

    pairs = [
        e.event_type
        for e in events
        if isinstance(e, (TransitionFired, TransitionCompleted)) and e.transition_name == "work"
    ]
    assert pairs == ["transition_fired", "transition_completed"] * 3


@pytest.mark.asyncio
async def test_a_firing_already_in_flight_is_announced_before_landing():
    bus = create_event_bus()
    events = _recorder(bus)
    graph = _route_graph()
    await NetOperations.fire(graph, "route")

    _, count = await execute_with_events(graph, bus, "late")

    assert count == 1
    fired, completed = [e for e in events if isinstance(e, (TransitionFired, TransitionCompleted))]
    assert isinstance(fired, TransitionFired)
    assert fired.input_places == ["Zeta", "Alpha"]
    assert isinstance(completed, TransitionCompleted)
    assert completed.output_places == ["Ints"]


@pytest.mark.asyncio
async def test_slow_subscriber_receives_each_marking_in_order_before_pipeline_ends():
    bus = create_event_bus()
    events = _recorder(bus)
    delayed = []

    async def slow(event):
        if isinstance(event, TransitionFired):
            await asyncio.sleep(0.01)
        delayed.append(event)

    bus.subscribe(handler=slow)
    await execute_with_events(_build_simple_graph(), bus, "slow")

    assert delayed == events
    assert [e.place_token_counts for e in delayed if isinstance(e, TokensUpdated)] == [
        {"Input": 1, "Output": 0},
        {"Input": 0, "Output": 0},
        {"Input": 0, "Output": 1},
    ]


@pytest.mark.asyncio
async def test_cancelling_a_run_stops_blocked_deliveries():
    bus = create_event_bus()
    started = asyncio.Event()
    stopped = asyncio.Event()
    blocked = asyncio.Event()

    async def subscriber(event):
        try:
            await blocked.wait()
        finally:
            stopped.set()

    async def body(x: int) -> int:
        started.set()
        await blocked.wait()
        return x

    bus.subscribe(TransitionFired, handler=subscriber)
    graph = _single_transition_graph(body, [1])
    task = asyncio.create_task(execute_with_events(graph, bus, "cancel"))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    finally:
        blocked.set()
        await asyncio.gather(task, return_exceptions=True)
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_run_leaves_the_callers_log_intact_and_counts_only_new_firings():
    bus = create_event_bus()
    events = _recorder(bus)
    graph = _build_simple_graph()
    graph.record_events = True

    await execute_with_events(graph, bus, "first")
    assert [type(event).__name__ for event in graph.drain_events()] == ["Launched", "Landed"]
    size = len(events)
    await execute_with_events(graph, bus, "second")
    assert [e.event_type for e in events[size:]] == [
        "pipeline_started",
        "tokens_updated",
        "pipeline_completed",
    ]
    assert events[-1].transitions_fired == 0


@pytest.mark.asyncio
async def test_failed_run_detaches_its_observer_before_retry():
    bus = create_event_bus()
    events = _recorder(bus)
    graph = _single_transition_graph(_raise, [1])

    with pytest.raises(RuntimeError):
        await execute_with_events(graph, bus, "first")
    size = len(events)
    with pytest.raises(RuntimeError):
        await execute_with_events(graph, bus, "retry")

    assert [e.pipeline_name for e in events[size:] if isinstance(e, TransitionFired)] == ["retry"]
    assert events[-1].transitions_fired == 0


@pytest.mark.asyncio
async def test_cancelled_run_emits_pipeline_failed():
    bus = create_event_bus()
    events = _recorder(bus)
    started = asyncio.Event()

    async def body(x: int) -> int:
        started.set()
        await asyncio.Event().wait()
        return x

    graph = _single_transition_graph(body, [1])
    task = asyncio.create_task(execute_with_events(graph, bus, "cancel-emit"))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert isinstance(events[-1], PipelineFailed)
    assert events[-1].pipeline_name == "cancel-emit"
    assert events[-1].transitions_fired == 0


@pytest.mark.asyncio
async def test_zero_subscribers_skips_marking_construction(monkeypatch):
    from epimemer.visualization import instrumented_executor as exec_mod

    bus = create_event_bus()

    def boom(*_args, **_kwargs):
        raise AssertionError("should not build marking without subscribers")

    monkeypatch.setattr(exec_mod, "_marking", boom)
    graph = _build_simple_graph()
    result_graph, total = await execute_with_events(graph, bus, "silent")

    assert total == 1
    output_place = next(p for p in result_graph.places if p.name == "Output")
    assert output_place.tokens == [10]


@pytest.mark.asyncio
async def test_earlier_cancelled_firing_not_misattributed_to_later_exception(monkeypatch):
    from petritype import Failed, Runner

    bus = create_event_bus()
    events = _recorder(bus)
    graph = _build_simple_graph()
    captured = []
    real_observe = NetOperations.observe

    def spy_observe(net, callback):
        captured.append(callback)
        return real_observe(net, callback)

    async def fake_run(ctx):
        # Emit a cancelled failure to observers, then raise a non-firing RuntimeError.
        for callback in captured:
            callback(
                Failed(
                    firing=1,
                    transition="double",
                    kind="cancelled",
                    error="CancelledError",
                    put_back=(),
                ),
                (),
                ctx.net,
            )
        raise RuntimeError("outer runner failure")

    monkeypatch.setattr(NetOperations, "observe", staticmethod(spy_observe))
    monkeypatch.setattr(Runner, "run", staticmethod(fake_run))
    with pytest.raises(RuntimeError, match="outer runner failure"):
        await execute_with_events(graph, bus, "misattrib")

    assert isinstance(events[-1], PipelineFailed)
    assert events[-1].transition_name is None
    assert events[-1].error == "outer runner failure"
