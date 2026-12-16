"""Hypothesis property tests for timeline ordering (`epimemer.pipelines.timeline.ordering`)."""

from datetime import UTC, datetime, timedelta
from itertools import permutations

from hypothesis import given
from hypothesis import strategies as st

from epimemer.core.temporal import IntervalBasis
from epimemer.core.types import (
    OrderingConstraint,
    OrderingEdge,
    Timeline,
    Timepoint,
)
from epimemer.pipelines.timeline.ordering import (
    BasisFilter,
    OrderingGraph,
    active_timepoints,
    add_constraints,
    bounds_for,
    build_graph,
    date_derived_edges,
    dates_settle_order,
    find_any_cycle,
    points_after,
    points_before,
    points_between,
    run_checks,
    self_ordering_refusal,
)
from tests.strategies import (
    datetimes_utc,
    small_directed_graphs,
    timelines,
    timepoints,
)


@st.composite
def _tight_timepoints(draw: st.DrawFn, count: int) -> list[Timepoint]:
    """Generate `count` timepoints over a small shared grid to hit boundary equalities."""
    anchor = datetime(2020, 1, 1, tzinfo=UTC)
    ticks = [anchor + timedelta(days=i) for i in range(6)]
    points: list[Timepoint] = []
    for idx in range(count):
        kind = draw(st.sampled_from(("instant", "interval", "vague")))
        if kind == "vague":
            points.append(Timepoint(id=f"tp-{idx}", label=f"vague-{idx}"))
        elif kind == "instant":
            points.append(Timepoint(id=f"tp-{idx}", start=draw(st.sampled_from(ticks))))
        else:
            start_i = draw(st.integers(min_value=0, max_value=len(ticks) - 2))
            end_i = draw(st.integers(min_value=start_i + 1, max_value=len(ticks) - 1))
            points.append(Timepoint(id=f"tp-{idx}", start=ticks[start_i], end=ticks[end_i]))
    return points


@st.composite
def _ordering_graph_from_digraph(draw: st.DrawFn) -> OrderingGraph:
    node_ids, edge_pairs = draw(
        small_directed_graphs(min_nodes=1, max_nodes=7, allow_self_loops=False)
    )
    points = {nid: Timepoint(id=nid, label=f"p-{nid}") for nid in node_ids}
    graph = OrderingGraph(points=points)
    for i, (src, dst) in enumerate(edge_pairs):
        edge = OrderingEdge(earlier_id=src, later_id=dst, constraint_id=f"oc-{i}")
        graph.forward.setdefault(src, []).append(edge)
        graph.backward.setdefault(dst, []).append(edge)
    return graph


@st.composite
def _constrained_timelines(draw: st.DrawFn) -> Timeline:
    """A Timeline with mixed dated/undated points and arbitrary ordering constraints."""
    n_points = draw(st.integers(min_value=2, max_value=7))
    use_tight = draw(st.booleans())
    if use_tight:
        pts = draw(_tight_timepoints(n_points))
    else:
        pts = [draw(timepoints()).model_copy(update={"id": f"tp-{i}"}) for i in range(n_points)]

    node_ids = [tp.id for tp in pts]
    possible_pairs = [(a, b) for a in node_ids for b in node_ids if a != b]
    chosen_pairs = draw(
        st.lists(
            st.sampled_from(possible_pairs),
            min_size=0,
            max_size=min(14, len(possible_pairs)),
        )
    )
    constraints: list[OrderingConstraint] = []
    for idx, (earlier_id, later_id) in enumerate(chosen_pairs):
        constraints.append(
            OrderingConstraint(
                id=f"oc-{idx}",
                earlier_id=earlier_id,
                later_id=later_id,
                source_id=draw(st.sampled_from(("doc-a", "doc-b", "doc-c"))),
                basis=draw(st.sampled_from(list(IntervalBasis))),
                asserted_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
        )
    return Timeline(
        id="tl-prop",
        name="property timeline",
        timepoints=pts,
        constraints=constraints,
    )


# --- dates_settle_order strict partial order ---


@given(tp=timepoints())
def test_dates_settle_order_irreflexive(tp: Timepoint) -> None:
    assert dates_settle_order(tp, tp) is False


@given(a=timepoints(), b=timepoints())
def test_dates_settle_order_asymmetric(a: Timepoint, b: Timepoint) -> None:
    if dates_settle_order(a, b):
        assert dates_settle_order(b, a) is False


@given(triple=st.tuples(timepoints(), timepoints(), timepoints()))
def test_dates_settle_order_transitive_general(
    triple: tuple[Timepoint, Timepoint, Timepoint],
) -> None:
    for a, b, c in permutations(triple):
        if dates_settle_order(a, b) and dates_settle_order(b, c):
            assert dates_settle_order(a, c) is True


@given(pts=_tight_timepoints(4))
def test_dates_settle_order_strict_partial_order_on_tight_boundaries(
    pts: list[Timepoint],
) -> None:
    for a in pts:
        assert dates_settle_order(a, a) is False
    for a in pts:
        for b in pts:
            if dates_settle_order(a, b):
                assert dates_settle_order(b, a) is False
                for c in pts:
                    if dates_settle_order(b, c):
                        assert dates_settle_order(a, c) is True


# --- date_derived_edges acyclicity ---


@given(tl=timelines(max_points=10, allow_vague=True, allow_intervals=True))
def test_date_derived_edges_always_acyclic(tl: Timeline) -> None:
    clean_tl = tl.model_copy(update={"constraints": [], "temporal_contradictions": []})
    graph = build_graph(clean_tl)
    assert find_any_cycle(graph) is None


@given(pts=_tight_timepoints(8))
def test_date_derived_edges_always_acyclic_with_coincident_and_touching_points(
    pts: list[Timepoint],
) -> None:
    edges = date_derived_edges(pts)
    graph = OrderingGraph(points={tp.id: tp for tp in pts})
    for edge in edges:
        graph.forward.setdefault(edge.earlier_id, []).append(edge)
        graph.backward.setdefault(edge.later_id, []).append(edge)
    assert find_any_cycle(graph) is None


# --- points_before / points_after / points_between ---


@given(graph=_ordering_graph_from_digraph())
def test_points_before_and_after_duality(graph: OrderingGraph) -> None:
    after_sets = {pid: set(points_after(graph, pid)) for pid in graph.points}
    before_sets = {pid: set(points_before(graph, pid)) for pid in graph.points}

    for a in graph.points:
        assert a not in after_sets[a]
        assert a not in before_sets[a]
        for b in graph.points:
            assert (b in after_sets[a]) == (a in before_sets[b])


@given(graph=_ordering_graph_from_digraph())
def test_points_between_subset_of_after_intersect_before(graph: OrderingGraph) -> None:
    for a in graph.points:
        after_a = set(points_after(graph, a))
        for b in graph.points:
            before_b = set(points_before(graph, b))
            between = points_between(graph, a, b)
            assert between == sorted(set(between))
            assert set(between) <= (after_a & before_b)
            assert set(between) == (after_a & before_b)


# --- add_constraints idempotence and self-ordering refusal ---


@given(
    tl=timelines(max_points=6, allow_vague=True, allow_intervals=True),
    source_id=st.sampled_from(("doc-1", "doc-2")),
    basis=st.sampled_from(list(IntervalBasis)),
    at=datetimes_utc(),
    data=st.data(),
)
def test_add_constraints_idempotent_on_triple(
    tl: Timeline,
    source_id: str,
    basis: IntervalBasis,
    at: datetime,
    data: st.DataObject,
) -> None:
    if len(tl.timepoints) < 2:
        extra_pts = [
            Timepoint(id="tp-extra-0", label="first"),
            Timepoint(id="tp-extra-1", label="second"),
        ]
        tl = tl.model_copy(update={"timepoints": [*tl.timepoints, *extra_pts]})

    ids = [tp.id for tp in active_timepoints(tl)]
    earlier_id, later_id = data.draw(
        st.lists(st.sampled_from(ids), min_size=2, max_size=2, unique=True)
    )

    tl1, report1 = add_constraints(
        tl,
        [(earlier_id, later_id)],
        source_id=source_id,
        basis=basis,
        at=at,
    )
    assert len(report1.outcomes) == 1
    first = report1.outcomes[0]
    assert first.refused is None
    assert first.created is True
    assert first.constraint_id is not None

    tl2, report2 = add_constraints(
        tl1,
        [(earlier_id, later_id)],
        source_id=source_id,
        basis=basis,
        at=at,
    )
    assert len(report2.outcomes) == 1
    second = report2.outcomes[0]
    assert second.refused is None
    assert second.created is False
    assert second.constraint_id == first.constraint_id
    assert len(tl2.constraints) == len(tl1.constraints)

    # Repeating the pair in the same batch also creates only one constraint.
    tl_batch, batch_report = add_constraints(
        tl,
        [(earlier_id, later_id), (earlier_id, later_id)],
        source_id=source_id,
        basis=basis,
        at=at,
    )
    assert [o.created for o in batch_report.outcomes] == [True, False]
    assert batch_report.outcomes[0].constraint_id == batch_report.outcomes[1].constraint_id
    assert len(tl_batch.constraints) == len(tl.constraints) + 1


@given(
    tl=timelines(max_points=5, allow_vague=True, allow_intervals=True),
    basis=st.sampled_from(list(IntervalBasis)),
    at=datetimes_utc(),
    data=st.data(),
)
def test_add_constraints_refuses_self_ordering(
    tl: Timeline,
    basis: IntervalBasis,
    at: datetime,
    data: st.DataObject,
) -> None:
    if not tl.timepoints:
        tl = tl.model_copy(update={"timepoints": [Timepoint(id="tp-only", label="only")]})
    pid = data.draw(st.sampled_from([tp.id for tp in active_timepoints(tl)]))
    assert self_ordering_refusal(pid, pid) is not None

    tl_after, report = add_constraints(
        tl,
        [(pid, pid)],
        source_id="doc-self",
        basis=basis,
        at=at,
    )
    assert len(report.outcomes) == 1
    outcome = report.outcomes[0]
    assert outcome.refused is not None
    assert outcome.created is False
    assert outcome.constraint_id is None
    assert tl_after.constraints == tl.constraints


# --- run_checks termination and postconditions ---


@given(
    tl=_constrained_timelines(),
    basis=st.sampled_from(("all", "stated")),
    at=datetimes_utc(),
)
def test_run_checks_eliminates_cycles_and_crossed_bounds(
    tl: Timeline,
    basis: BasisFilter,
    at: datetime,
) -> None:
    result, opened = run_checks(tl, at=at, basis=basis)
    graph = build_graph(result, basis=basis)

    assert find_any_cycle(graph) is None
    for point in active_timepoints(result):
        if point.start is None:
            assert not bounds_for(graph, point.id).crossed

    # Running checks again on the resulting timeline finds nothing new.
    result_again, opened_again = run_checks(result, at=at, basis=basis)
    assert opened_again == []
    assert len(result_again.temporal_contradictions) == len(result.temporal_contradictions)
    assert len(result.temporal_contradictions) == len(tl.temporal_contradictions) + len(opened)
