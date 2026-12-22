"""Hypothesis property tests for visualization components and scripts/bench.py."""

import asyncio
import importlib.util
import os
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from epimemer.core.types import (
    CalendarRule,
    PeriodicRule,
    Recurrence,
    Timeline,
    Timepoint,
)
from epimemer.visualization import hub as hubmod
from epimemer.visualization.event_bus import create_event_bus
from epimemer.visualization.events import (
    EdgeStored,
    EdgeView,
    Event,
    EventCategory,
    NodeStored,
    NodeView,
    PipelineCompleted,
    PipelineFailed,
    PipelineStarted,
    TransitionCompleted,
    _recurrence_window,
)
from epimemer.visualization.exposure import (
    LOOPBACK_HOSTS,
    STRUCTURAL_FIELDS,
    STRUCTURAL_NODE_FIELDS,
    on_loopback,
    structural_record,
)
from epimemer.visualization.phase_events import linear_topology, phase_pipeline

_BENCH_PATH = Path(__file__).resolve().parents[2] / "scripts" / "bench.py"


def _load_bench():
    spec = importlib.util.spec_from_file_location("bench_under_test", _BENCH_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BENCH = _load_bench()

_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
    max_size=40,
)
_IDENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=16)


def _node_event(graph: str = "g", node_id: str = "n1") -> NodeStored:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return NodeStored(
        graph=graph,
        node=NodeView(
            node_id=node_id,
            node_type="fact",
            content="claim",
            status="active",
            source_id="s1",
            extraction_method="agent",
            confidence=0.8,
            retrieved_at=None,
            created_at=now,
            graph=graph,
        ),
    )


def _edge_event(graph: str = "g", edge_id: str = "e1") -> EdgeStored:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return EdgeStored(
        graph=graph,
        edge=EdgeView(
            edge_id=edge_id,
            src_id="a",
            dst_id="b",
            edge_type="supports",
            created_at=now,
            graph=graph,
        ),
    )


def _pipeline_event(name: str = "p") -> PipelineStarted:
    return PipelineStarted(pipeline_name=name, place_names=["start"], transition_names=[])


# --- InProcessEventBus properties ---


@given(
    kinds=st.lists(st.sampled_from(["node", "edge", "pipeline"]), min_size=1, max_size=25),
)
@settings(max_examples=40)
def test_event_bus_routing_filters(kinds: list[str]) -> None:
    """Global, category, exact type, and base Event subscriptions all match exactly."""

    async def _run() -> None:
        bus = create_event_bus()
        got_global: list[Event] = []
        got_base: list[Event] = []
        got_graph: list[Event] = []
        got_pipeline: list[Event] = []
        got_node: list[Event] = []
        got_base_graph: list[Event] = []

        bus.subscribe(handler=got_global.append)
        bus.subscribe(Event, handler=got_base.append)
        bus.subscribe(category=EventCategory.GRAPH, handler=got_graph.append)
        bus.subscribe(category=EventCategory.PIPELINE, handler=got_pipeline.append)
        bus.subscribe(NodeStored, handler=got_node.append)
        bus.subscribe(Event, category=EventCategory.GRAPH, handler=got_base_graph.append)

        events: list[Event] = []
        for idx, kind in enumerate(kinds):
            if kind == "node":
                events.append(_node_event(node_id=f"n{idx}"))
            elif kind == "edge":
                events.append(_edge_event(edge_id=f"e{idx}"))
            else:
                events.append(_pipeline_event(name=f"p{idx}"))

        for event in events:
            await bus.publish(event)

        assert got_global == events
        assert got_base == events
        assert got_graph == [e for e in events if e.category == EventCategory.GRAPH]
        assert got_pipeline == [e for e in events if e.category == EventCategory.PIPELINE]
        assert got_node == [e for e in events if isinstance(e, NodeStored)]
        assert got_base_graph == got_graph

    asyncio.run(_run())


@given(
    delays_a=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=12),
    delays_b=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=12),
)
@settings(max_examples=30)
def test_ordered_publisher_preserves_fifo_per_subscriber(
    delays_a: list[int], delays_b: list[int]
) -> None:
    """ordered_publisher delivers events in strict FIFO order per subscriber under async jitter."""
    count = min(len(delays_a), len(delays_b))

    async def _run() -> None:
        bus = create_event_bus()
        seen_a: list[str] = []
        seen_b: list[str] = []

        async def handler_a(event: Event) -> None:
            assert isinstance(event, NodeStored)
            idx = int(event.node.node_id)
            for _ in range(delays_a[idx]):
                await asyncio.sleep(0)
            seen_a.append(event.node.node_id)

        async def handler_b(event: Event) -> None:
            assert isinstance(event, NodeStored)
            idx = int(event.node.node_id)
            for _ in range(delays_b[idx]):
                await asyncio.sleep(0)
            seen_b.append(event.node.node_id)

        bus.subscribe(NodeStored, handler=handler_a)
        bus.subscribe(NodeStored, handler=handler_b)

        expected = [str(i) for i in range(count)]
        async with bus.ordered_publisher() as publish:
            for item in expected:
                publish(_node_event(node_id=item))

        assert seen_a == expected
        assert seen_b == expected

    asyncio.run(_run())


@given(
    total=st.integers(min_value=2, max_value=15),
    stop_after=st.integers(min_value=0, max_value=14),
)
@settings(max_examples=30)
def test_event_bus_zero_delivery_after_unsubscribe(total: int, stop_after: int) -> None:
    """Unsubscribing stops all subsequent deliveries for both publish and ordered_publisher."""
    cutoff = min(stop_after, total - 1)

    async def _run() -> None:
        bus = create_event_bus()
        seen: list[str] = []
        unsub = None

        async def handler(event: Event) -> None:
            assert isinstance(event, NodeStored)
            seen.append(event.node.node_id)
            await asyncio.sleep(0)
            if int(event.node.node_id) == cutoff and unsub is not None:
                unsub()

        unsub = bus.subscribe(NodeStored, handler=handler)

        async with bus.ordered_publisher() as publish:
            for i in range(total):
                publish(_node_event(node_id=str(i)))

        assert seen == [str(i) for i in range(cutoff + 1)]
        assert not bus.has_subscribers

        # Further direct publishes also deliver nothing.
        await bus.publish(_node_event(node_id="after"))
        assert seen == [str(i) for i in range(cutoff + 1)]

    asyncio.run(_run())


@given(
    n_good=st.integers(min_value=1, max_value=5),
    n_bad=st.integers(min_value=1, max_value=5),
    n_events=st.integers(min_value=1, max_value=6),
)
@settings(max_examples=25)
def test_event_bus_isolates_handler_exceptions(n_good: int, n_bad: int, n_events: int) -> None:
    """Raising subscribers never break publishers or healthy sibling subscribers."""

    async def _run() -> None:
        bus = create_event_bus()
        counts = [0] * n_good

        async def bad(_event: Event) -> None:
            raise RuntimeError("subscriber failed")

        for _ in range(n_bad):
            bus.subscribe(handler=bad)
        for idx in range(n_good):

            def _make(i: int):
                def good(_event: Event) -> None:
                    counts[i] += 1

                return good

            bus.subscribe(handler=_make(idx))

        for i in range(n_events):
            await bus.publish(_node_event(node_id=f"n{i}"))

        assert counts == [n_events] * n_good

    asyncio.run(_run())


# --- phase_events properties ---


@given(phases=st.lists(_IDENT, unique=True, max_size=12))
def test_linear_topology_structural_invariants(phases: list[str]) -> None:
    """linear_topology builds a valid connected chain with exact place and edge counts."""
    places, transitions, edges = linear_topology(phases)

    assert transitions == phases
    assert len(places) == len(phases) + 1
    assert len(edges) == 2 * len(phases)
    assert places[0] == "start"

    for i, phase_name in enumerate(phases):
        in_edge = edges[2 * i]
        out_edge = edges[2 * i + 1]
        assert in_edge.source == places[i]
        assert in_edge.target == phase_name
        assert out_edge.source == phase_name
        assert out_edge.target == places[i + 1]


@given(
    phases=st.lists(_IDENT, min_size=1, max_size=8, unique=True),
    run_count=st.integers(min_value=0, max_value=8),
    fail_at=st.one_of(st.none(), st.integers(min_value=0, max_value=7)),
    values=st.lists(st.integers(min_value=0, max_value=50), min_size=8, max_size=8),
)
@settings(max_examples=40)
def test_phase_pipeline_invariants(
    phases: list[str],
    run_count: int,
    fail_at: int | None,
    values: list[int],
) -> None:
    """Watched and unwatched runs return identical values; terminal event and counts stay exact."""
    steps = min(run_count, len(phases))
    will_fail = fail_at is not None and fail_at < steps

    async def _execute(bus):
        results: list[int] = []
        async with phase_pipeline(bus, "prop-pipe", phases) as phase:
            for idx in range(steps):
                name = phases[idx]
                val = values[idx]

                async def work(v: int = val, should_fail: bool = (idx == fail_at)) -> int:
                    if should_fail:
                        raise ValueError(f"boom-{v}")
                    return v

                results.append(await phase(name, work, tokens=int))
        return results

    async def _run() -> None:
        bus = create_event_bus()
        received: list[Event] = []
        bus.subscribe(handler=received.append)

        if will_fail:
            try:
                await _execute(bus)
                raise AssertionError("expected ValueError")
            except ValueError as watched_err:
                try:
                    await _execute(None)
                    raise AssertionError("expected ValueError")
                except ValueError as unwatched_err:
                    assert str(watched_err) == str(unwatched_err)
        else:
            watched = await _execute(bus)
            unwatched = await _execute(None)
            assert watched == unwatched

        terminals = [e for e in received if isinstance(e, (PipelineCompleted, PipelineFailed))]
        assert len(terminals) == 1
        terminal = terminals[0]
        assert received[-1] is terminal

        completed_transitions = [e for e in received if isinstance(e, TransitionCompleted)]
        assert terminal.transitions_fired == len(completed_transitions)

        if will_fail:
            assert isinstance(terminal, PipelineFailed)
            assert terminal.transition_name == phases[fail_at]
            assert terminal.transitions_fired == fail_at
        else:
            assert isinstance(terminal, PipelineCompleted)
            assert terminal.transitions_fired == steps

    asyncio.run(_run())


# --- exposure & hub security / filtering properties ---


_JSON_SCALAR = st.one_of(st.none(), st.booleans(), st.integers(-1000, 1000), _SAFE_TEXT)
_JSON_VALUE: st.SearchStrategy[Any] = st.recursive(
    _JSON_SCALAR,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(_SAFE_TEXT, children, max_size=4),
    ),
    max_leaves=10,
)


@given(
    record=st.dictionaries(
        st.one_of(
            st.sampled_from(
                (*STRUCTURAL_FIELDS, "query", "response_text", "secret", "arguments", "prompt")
            ),
            _SAFE_TEXT,
        ),
        _JSON_VALUE,
        max_size=12,
    ),
    nodes=st.one_of(
        st.none(),
        st.lists(
            st.dictionaries(
                st.one_of(st.sampled_from((*STRUCTURAL_NODE_FIELDS, "content", "raw")), _SAFE_TEXT),
                _JSON_SCALAR,
                max_size=6,
            ),
            max_size=5,
        ),
    ),
)
def test_structural_record_strips_unknown_keys_and_text(
    record: dict[str, Any], nodes: list[dict[str, Any]] | None
) -> None:
    """structural_record never leaks non-structural keys and always empties query/response_text."""
    candidate = {**record, "retrieved": nodes}
    stripped = structural_record(candidate)

    allowed_top = set(STRUCTURAL_FIELDS) | {"query", "response_text"}
    assert set(stripped.keys()) <= allowed_top
    assert stripped["query"] == ""
    assert stripped["response_text"] == ""
    if nodes is None:
        assert stripped["retrieved"] is None
    else:
        assert isinstance(stripped["retrieved"], list)
        allowed_node = set(STRUCTURAL_NODE_FIELDS)
        for item in stripped["retrieved"]:
            assert set(item.keys()) <= allowed_node


@given(host=_SAFE_TEXT)
def test_on_loopback_matches_exact_allowlist(host: str) -> None:
    assert on_loopback(host) is (host in LOOPBACK_HOSTS)


@given(
    segments=st.lists(
        st.one_of(
            st.sampled_from(["", ".", "..", "index.html", "assets", "app.js"]),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", max_size=10),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_requested_file_never_produces_absolute_path_escape(segments: list[str]) -> None:
    """_requested_file returns a relative normalised path; climbs stay explicit as '..'."""
    route_path = "/".join(segments)
    requested = hubmod._requested_file(route_path)

    assert not os.path.isabs(requested)
    bundle_root = Path("/tmp/epimemer-bundle-root").resolve()
    resolved = (bundle_root / requested).resolve()
    escapes_root = not resolved.is_relative_to(bundle_root)
    if escapes_root:
        assert requested == ".." or requested.startswith(f"..{os.sep}")


@given(
    event_session=_IDENT,
    browser_session=st.one_of(st.none(), _IDENT),
    event_graph=st.one_of(st.just(""), _IDENT, st.lists(_IDENT, max_size=2)),
    browser_graphs=st.one_of(st.none(), st.sets(_IDENT, max_size=4)),
)
def test_hub_subscribed_prevents_cross_session_and_cross_graph_leaks(
    event_session: str,
    browser_session: str | None,
    event_graph: Any,
    browser_graphs: set[str] | None,
) -> None:
    """_subscribed never leaks across sessions or graphs, and tolerates non-string graphs."""
    payload = {"session_id": event_session, "graph": event_graph}
    state = {"session": browser_session, "graphs": browser_graphs}

    matched = hubmod._subscribed(payload)(state)

    if browser_session is None or browser_session != event_session:
        assert matched is False
    elif browser_graphs is None or event_graph == "":
        assert matched is True
    elif not isinstance(event_graph, str):
        assert matched is False
    else:
        assert matched is (event_graph in browser_graphs)


@given(
    scheme=st.sampled_from(["http", "https", "ws", "wss", "ftp", "file"]),
    host=st.sampled_from(["127.0.0.1", "localhost", "[::1]", "evil.com", "localhost.evil.com"]),
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
    loopback=st.booleans(),
)
def test_hub_allowed_origin_blocks_remote_origins_on_loopback(
    scheme: str, host: str, port: int | None, loopback: bool
) -> None:
    """Loopback hubs accept only loopback http(s) origins; non-loopback hubs accept any."""
    netloc = f"{host}:{port}" if port is not None else host
    origin = f"{scheme}://{netloc}"
    allowed = hubmod._allowed_origin(origin, loopback=loopback)

    if not loopback:
        assert allowed is True
    else:
        is_loopback_host = host in {"127.0.0.1", "localhost", "[::1]"}
        assert allowed is (scheme in {"http", "https"} and is_loopback_host)


# --- events._recurrence_window properties ---


_EXTREME_DATES = st.one_of(
    st.datetimes(
        min_value=datetime(1, 1, 1),
        max_value=datetime(1, 12, 31),
        timezones=st.just(UTC),
    ),
    st.datetimes(
        min_value=datetime(9999, 1, 1),
        max_value=datetime(9999, 12, 31, 23, 59, 59),
        timezones=st.just(UTC),
    ),
    st.datetimes(
        min_value=datetime(1900, 1, 1),
        max_value=datetime(2100, 12, 31),
        timezones=st.just(UTC),
    ),
)


@given(
    point_dates=st.lists(
        st.tuples(_EXTREME_DATES, st.one_of(st.none(), _EXTREME_DATES)),
        max_size=6,
    ),
    reference_time=st.one_of(st.none(), _EXTREME_DATES),
    period_days=st.integers(min_value=1, max_value=40000),
    use_calendar=st.booleans(),
)
def test_recurrence_window_clamps_extremes_and_covers_all_dated_moments(
    point_dates: list[tuple[datetime, datetime | None]],
    reference_time: datetime | None,
    period_days: int,
    use_calendar: bool,
) -> None:
    """_recurrence_window never overflows and always covers every active dated moment."""
    timepoints: list[Timepoint] = []
    all_moments: list[datetime] = []
    for idx, (a, b) in enumerate(point_dates):
        if b is not None:
            start, end = (a, b) if a <= b else (b, a)
            all_moments.extend((start, end))
        else:
            start, end = a, None
            all_moments.append(start)
        timepoints.append(Timepoint(id=f"tp-{idx}", start=start, end=end))

    timeline = Timeline(name="prop-tl", timepoints=timepoints, reference_time=reference_time)
    rule = (
        CalendarRule(rrule="DTSTART:20200101T000000Z\nRRULE:FREQ=YEARLY")
        if use_calendar
        else PeriodicRule(
            anchor=datetime(2020, 1, 1, tzinfo=UTC),
            period=timedelta(days=period_days),
        )
    )
    recurrence = Recurrence(label="prop-rule", rule=rule, duration=timedelta(hours=1))

    window = _recurrence_window(timeline, recurrence)

    if not all_moments and reference_time is None:
        assert window is None
        return

    assert window is not None
    w_start, w_end = window
    assert w_start <= w_end
    expected_moments = all_moments if all_moments else [reference_time]
    assert w_start <= min(expected_moments)
    assert max(expected_moments) <= w_end


# --- scripts/bench.py properties ---


@given(
    values=st.lists(
        st.floats(allow_nan=False, allow_infinity=False, min_value=-1e9, max_value=1e9),
        min_size=1,
        max_size=60,
    ),
    pct1=st.floats(min_value=-10.0, max_value=110.0, allow_nan=False),
    pct2=st.floats(min_value=-10.0, max_value=110.0, allow_nan=False),
    seed=st.integers(min_value=0, max_value=2**31 - 1),
)
def test_bench_percentile_invariants(
    values: list[float], pct1: float, pct2: float, seed: int
) -> None:
    """_percentile stays in bounds, picks a real member, is permutation-invariant and monotonic."""
    lo, hi = (pct1, pct2) if pct1 <= pct2 else (pct2, pct1)
    p_lo = _BENCH._percentile(values, lo)
    p_hi = _BENCH._percentile(values, hi)

    assert min(values) <= p_lo <= p_hi <= max(values)
    assert p_lo in values
    assert p_hi in values

    shuffled = list(values)
    random.Random(seed).shuffle(shuffled)
    assert _BENCH._percentile(shuffled, lo) == p_lo
    assert _BENCH._percentile(shuffled, hi) == p_hi


def test_bench_percentile_empty_returns_zero() -> None:
    assert _BENCH._percentile([], 95) == 0.0


@given(
    nodes_a=st.integers(min_value=1, max_value=100_000),
    nodes_b=st.integers(min_value=1, max_value=100_000),
    segments=st.integers(min_value=1, max_value=50),
    facts=st.integers(min_value=0, max_value=50),
)
def test_bench_document_count_positive_and_monotonic(
    nodes_a: int, nodes_b: int, segments: int, facts: int
) -> None:
    lo, hi = (nodes_a, nodes_b) if nodes_a <= nodes_b else (nodes_b, nodes_a)
    count_lo = _BENCH._document_count(lo, segments, facts)
    count_hi = _BENCH._document_count(hi, segments, facts)

    assert count_lo >= 1
    assert count_hi >= count_lo


@given(
    words=st.lists(
        st.one_of(
            st.sampled_from(
                ["The", "While", "Because", "after", "before", "during", "near", "the"]
            ),
            st.text(
                alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
                min_size=1,
                max_size=12,
            ),
        ),
        min_size=1,
        max_size=15,
    ),
    seed=st.integers(min_value=0, max_value=2**31 - 1),
)
def test_bench_restate_preserves_first_word_and_never_empties(words: list[str], seed: int) -> None:
    sentence = " ".join(words)
    restated = _BENCH._restate(sentence, random.Random(seed))

    assert restated
    assert restated.split()[0] == words[0]
