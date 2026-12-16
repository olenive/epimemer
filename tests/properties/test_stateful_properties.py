"""Stateful Hypothesis tests (RuleBasedStateMachine) for Epimemer.

Covers three stateful domains:
1. Timeline ordering: adding points/constraints, cycle & crossed-bounds checks,
   retire_constraint, hold, clear_holds, and split_timepoint.
2. Recurrence lifecycle: periodic & calendar rules, cancellations, moves,
   bound changes, and materialisation idempotence.
3. Node lifecycle: alternating retirement/restoration spells and point-in-time
   queries via was_active_at against an interval-list reference model.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from itertools import islice

from dateutil.rrule import rrulestr
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from epimemer.core.temporal import IntervalBasis
from epimemer.core.types import (
    CalendarRule,
    EpistemicNode,
    Fact,
    Inference,
    NodeStatus,
    PeriodicRule,
    RecurrenceBounds,
    RecurrenceExceptionKind,
    Timeline,
    Topic,
    contradiction_points,
    was_active_at,
    with_retirement,
    with_return,
)
from epimemer.pipelines.timeline.functions import add_timepoint
from epimemer.pipelines.timeline.ordering import (
    active_timepoints,
    add_constraints,
    bounds_for,
    build_graph,
    contested_points,
    find_any_cycle,
    hold,
    points_after,
    points_before,
    retire_constraint,
    run_checks,
    split_timepoint,
)
from epimemer.pipelines.timeline.recurrence import (
    add_recurrence,
    end_recurrence,
    materialise,
    materialised_ids,
    materialised_timepoint,
    nearest_occurrence,
    next_occurrence,
    occurrences_in_window,
    preview,
    record_exception,
)
from tests.strategies import calendar_rules

_STATEFUL_SETTINGS = settings(
    max_examples=40,
    stateful_step_count=20,
    deadline=None,
)

_RETIREMENT_STATUSES: tuple[NodeStatus, ...] = tuple(
    status for status in NodeStatus if status is not NodeStatus.ACTIVE
)

_ORDERING_SOURCES: tuple[str, ...] = ("src-a", "src-b", "src-c")
_ORDERING_BASES: tuple[IntervalBasis, ...] = (IntervalBasis.STATED, IntervalBasis.INFERRED)
_ORDERING_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)

_PERIODIC_PERIODS: tuple[timedelta, ...] = (
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(days=1),
    timedelta(days=3),
    timedelta(days=7),
    timedelta(days=14),
)

_RECURRENCE_DURATIONS: tuple[timedelta, ...] = (
    timedelta(0),
    timedelta(minutes=30),
    timedelta(hours=2),
)

_NON_UTC_OFFSET = timezone(timedelta(hours=5, minutes=30))


# --- Pure helpers ---


def _initial_ordering_timeline() -> Timeline:
    """Build a small timeline mixing dated instants, overlapping intervals, and undated points."""
    tl = Timeline(id="tl-stateful-ordering", name="Ordering State Machine")
    tl, _ = add_timepoint(
        tl,
        start=datetime(2000, 1, 10, tzinfo=UTC),
        label="early instant",
    )
    tl, _ = add_timepoint(
        tl,
        start=datetime(2000, 1, 15, tzinfo=UTC),
        end=datetime(2000, 1, 25, tzinfo=UTC),
        label="interval alpha",
    )
    tl, _ = add_timepoint(
        tl,
        start=datetime(2000, 1, 20, tzinfo=UTC),
        end=datetime(2000, 1, 30, tzinfo=UTC),
        label="interval beta",
    )
    tl, _ = add_timepoint(tl, label="vague one")
    tl, _ = add_timepoint(tl, label="vague two")
    return tl


def _open_contradictions(timeline: Timeline):
    return [c for c in timeline.temporal_contradictions if c.is_open]


def _splittable_pairs(timeline: Timeline) -> list[tuple[str, str]]:
    """Return (contradiction_id, point_id) pairs in deterministic timeline order."""
    active = active_timepoints(timeline)
    pairs: list[tuple[str, str]] = []
    for contradiction in _open_contradictions(timeline):
        touched = contradiction_points(contradiction)
        for point in active:
            if point.id in touched and point.label is not None and point.label.strip():
                pairs.append((contradiction.id, point.id))
    return pairs


def _sample_calendar_grid(rule: CalendarRule, count: int = 10) -> list[datetime]:
    return [
        dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        for dt in islice(rrulestr(rule.rrule), count)
    ]


def _in_effective_bounds(
    moment: datetime,
    lower: datetime | None,
    upper: datetime | None,
) -> bool:
    return (lower is None or moment >= lower) and (upper is None or moment <= upper)


def _to_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _format_moment(moment_utc: datetime, tz_mode: str) -> datetime:
    if tz_mode == "naive":
        return moment_utc.replace(tzinfo=None)
    if tz_mode == "offset":
        return moment_utc.astimezone(_NON_UTC_OFFSET)
    return moment_utc


def _model_active_at(
    intervals: Sequence[tuple[datetime, datetime | None]],
    moment: datetime,
) -> bool:
    at_utc = _to_utc(moment)
    return any(start <= at_utc and (end is None or at_utc < end) for start, end in intervals)


def _make_node(kind: str, created_at: datetime) -> EpistemicNode:
    if kind == "fact":
        return Fact(
            content="Saint Petersburg is the capital", source_id="seg-1", created_at=created_at
        )
    if kind == "inference":
        return Inference(content="The city changed names", source_id="seg-1", created_at=created_at)
    return Topic(content="Saint Petersburg", created_at=created_at)


# --- 1. Timeline Ordering State Machine ---


class TimelineOrderingStateMachine(RuleBasedStateMachine):
    """Stateful model exercising timeline ordering, contradiction checks, and verdicts."""

    def __init__(self) -> None:
        super().__init__()
        self.timeline = _initial_ordering_timeline()
        self.clock = datetime(2025, 1, 1, tzinfo=UTC)
        self.point_seq = 0
        self.seen_point_ids: set[str] = {pt.id for pt in self.timeline.timepoints}
        self.seen_constraint_ids: set[str] = set()

    def _tick(self) -> datetime:
        self.clock = self.clock + timedelta(seconds=1)
        return self.clock

    @precondition(lambda self: len(active_timepoints(self.timeline)) < 12)
    @rule(
        kind=st.sampled_from(("instant", "interval", "vague")),
        day_offset=st.integers(min_value=0, max_value=45),
        span_days=st.integers(min_value=1, max_value=12),
        with_label=st.booleans(),
    )
    def add_timepoint_rule(
        self,
        kind: str,
        day_offset: int,
        span_days: int,
        with_label: bool,
    ) -> None:
        self.point_seq += 1
        label = f"point-{self.point_seq}" if (kind == "vague" or with_label) else None
        start: datetime | None = None
        end: datetime | None = None
        if kind == "instant":
            start = _ORDERING_EPOCH + timedelta(days=day_offset)
        elif kind == "interval":
            start = _ORDERING_EPOCH + timedelta(days=day_offset)
            end = start + timedelta(days=span_days)

        self.timeline, tp = add_timepoint(
            self.timeline,
            start=start,
            end=end,
            label=label,
        )
        if start is not None:
            self.timeline, _ = run_checks(self.timeline, at=self._tick())

        self.seen_point_ids.add(tp.id)
        assert tp.id in {pt.id for pt in active_timepoints(self.timeline)}

    @precondition(lambda self: len(active_timepoints(self.timeline)) >= 2)
    @rule(
        data=st.data(),
        source_id=st.sampled_from(_ORDERING_SOURCES),
        basis=st.sampled_from(_ORDERING_BASES),
        batch_size=st.integers(min_value=1, max_value=2),
        allow_self_edge=st.booleans(),
    )
    def add_constraint_rule(
        self,
        data: st.DataObject,
        source_id: str,
        basis: IntervalBasis,
        batch_size: int,
        allow_self_edge: bool,
    ) -> None:
        active_ids = [pt.id for pt in active_timepoints(self.timeline)]
        pairs: list[tuple[str, str]] = []
        for _ in range(batch_size):
            a = data.draw(st.sampled_from(active_ids))
            if allow_self_edge and data.draw(st.integers(min_value=0, max_value=5)) == 0:
                b = a
            else:
                others = [pid for pid in active_ids if pid != a]
                b = data.draw(st.sampled_from(others))
            pairs.append((a, b))

        # Snapshot existing non-retired triples and held contradictions before the write.
        existing_live: dict[tuple[str, str, str], str] = {
            (c.earlier_id, c.later_id, c.source_id): c.id
            for c in self.timeline.constraints
            if c.retired is None
        }
        held_before = {
            c.id: contradiction_points(c) for c in _open_contradictions(self.timeline) if c.held
        }

        self.timeline, report = add_constraints(
            self.timeline,
            pairs,
            source_id=source_id,
            basis=basis,
            because="stateful assertion",
            at=self._tick(),
        )
        assert report.refused is None
        assert len(report.outcomes) == len(pairs)

        touched: set[str] = set()
        for (earlier_id, later_id), outcome in zip(pairs, report.outcomes, strict=True):
            if earlier_id == later_id:
                assert outcome.refused is not None
                assert outcome.constraint_id is None
                assert not outcome.created
                continue

            triple = (earlier_id, later_id, source_id)
            assert outcome.refused is None
            assert outcome.constraint_id is not None
            if triple in existing_live:
                assert not outcome.created
                assert outcome.constraint_id == existing_live[triple]
            else:
                assert outcome.created
                existing_live[triple] = outcome.constraint_id
                self.seen_constraint_ids.add(outcome.constraint_id)
                touched |= {earlier_id, later_id}

        # Every held open contradiction touched by a newly created constraint must be un-held.
        by_id = {c.id: c for c in self.timeline.temporal_contradictions}
        for cid, points in held_before.items():
            if points & touched:
                assert not by_id[cid].held

    @precondition(lambda self: bool(_open_contradictions(self.timeline)))
    @rule(data=st.data())
    def retire_constraint_from_open_contradiction(self, data: st.DataObject) -> None:
        open_cs = _open_contradictions(self.timeline)
        contradiction = data.draw(st.sampled_from(open_cs))
        constraint_id = data.draw(st.sampled_from(contradiction.constraint_ids))

        self.timeline, report = retire_constraint(
            self.timeline,
            contradiction_id=contradiction.id,
            constraint_id=constraint_id,
            because="withdrawn in stateful test",
            at=self._tick(),
        )
        assert report.refused is None
        assert report.contradiction_id == contradiction.id

        updated_c = next(
            c for c in self.timeline.temporal_contradictions if c.id == contradiction.id
        )
        assert not updated_c.is_open
        assert not updated_c.held

        retired_constraint = next(c for c in self.timeline.constraints if c.id == constraint_id)
        assert retired_constraint.retired is not None

    @precondition(lambda self: bool(_open_contradictions(self.timeline)))
    @rule(data=st.data())
    def hold_open_contradiction(self, data: st.DataObject) -> None:
        open_cs = _open_contradictions(self.timeline)
        contradiction = data.draw(st.sampled_from(open_cs))

        self.timeline, report = hold(
            self.timeline,
            contradiction_id=contradiction.id,
            because="awaiting more evidence",
            at=self._tick(),
        )
        assert report.refused is None
        updated_c = next(
            c for c in self.timeline.temporal_contradictions if c.id == contradiction.id
        )
        assert updated_c.is_open
        assert updated_c.held

    @precondition(
        lambda self: (
            len(active_timepoints(self.timeline)) < 15 and bool(_splittable_pairs(self.timeline))
        )
    )
    @rule(data=st.data())
    def split_point_on_contradiction(self, data: st.DataObject) -> None:
        pairs = _splittable_pairs(self.timeline)
        contradiction_id, point_id = data.draw(st.sampled_from(pairs))
        original = next(pt for pt in active_timepoints(self.timeline) if pt.id == point_id)

        eligible = [
            c.id
            for c in self.timeline.constraints
            if c.retired is None and point_id in (c.earlier_id, c.later_id)
        ]
        if eligible:
            to_move = data.draw(
                st.lists(
                    st.sampled_from(eligible),
                    min_size=1,
                    max_size=len(eligible),
                    unique=True,
                )
            )
        else:
            to_move = []

        before_ids = {c.id for c in self.timeline.constraints}
        self.timeline, report = split_timepoint(
            self.timeline,
            contradiction_id=contradiction_id,
            point_id=point_id,
            constraints_to_move=to_move,
            because="two separate events",
            at=self._tick(),
        )
        assert report.refused is None
        assert report.new_timepoint_id is not None

        self.seen_point_ids.add(report.new_timepoint_id)
        for c in self.timeline.constraints:
            if c.id not in before_ids:
                self.seen_constraint_ids.add(c.id)

        new_pt = next(
            pt for pt in active_timepoints(self.timeline) if pt.id == report.new_timepoint_id
        )
        assert new_pt.start is None
        assert new_pt.end is None
        assert new_pt.label == original.label
        assert new_pt.split_from == point_id

        updated_c = next(
            c for c in self.timeline.temporal_contradictions if c.id == contradiction_id
        )
        assert not updated_c.is_open

    @invariant()
    def ordering_invariants(self) -> None:
        # Append-only storage: points and constraints are never deleted.
        stored_point_ids = {pt.id for pt in self.timeline.timepoints}
        stored_constraint_ids = {c.id for c in self.timeline.constraints}
        assert self.seen_point_ids <= stored_point_ids
        assert self.seen_constraint_ids <= stored_constraint_ids

        # 1. Live graph has no cycles.
        graph = build_graph(self.timeline)
        assert find_any_cycle(graph) is None

        # 2. No undated active point has crossed bounds.
        for pt in active_timepoints(self.timeline):
            if pt.start is None:
                assert not bounds_for(graph, pt.id).crossed

        # 3. Every open contradiction names at least one constraint.
        open_ids: set[str] = set()
        for contradiction in self.timeline.temporal_contradictions:
            if contradiction.is_open:
                assert len(contradiction.constraint_ids) >= 1
                open_ids.add(contradiction.id)

        # Contested points map only to open contradictions.
        for cid in contested_points(self.timeline).values():
            assert cid in open_ids

        # 4. points_before / points_after duality and irreflexivity on the live graph.
        point_ids = list(graph.points)
        after_map = {pid: set(points_after(graph, pid)) for pid in point_ids}
        before_map = {pid: set(points_before(graph, pid)) for pid in point_ids}
        for a in point_ids:
            assert a not in after_map[a]
            assert a not in before_map[a]
            for b in point_ids:
                assert (b in after_map[a]) == (a in before_map[b])

        # 5. Calling run_checks again is a no-op.
        rechecked, newly_opened = run_checks(self.timeline, at=self.clock)
        assert newly_opened == []
        assert len(rechecked.temporal_contradictions) == len(self.timeline.temporal_contradictions)


# --- 2. Recurrence Lifecycle State Machine ---


class RecurrenceLifecycleStateMachine(RuleBasedStateMachine):
    """Stateful model for recurrences, exceptions, end bounds, and materialisation."""

    def __init__(self) -> None:
        super().__init__()
        self.timeline = Timeline(id="tl-stateful-recurrence", name="Recurrence State Machine")
        self.clock = datetime(2025, 1, 1, tzinfo=UTC)
        self.rec_seq = 0
        # Reference model keyed by recurrence_id and (recurrence_id, occurrence_start).
        self.grids: dict[str, list[datetime]] = {}
        self.bounds_start: dict[str, datetime | None] = {}
        self.effective_end: dict[str, datetime | None] = {}
        self.exceptions: dict[
            tuple[str, datetime], tuple[RecurrenceExceptionKind, datetime | None]
        ] = {}
        self.materialised: dict[tuple[str, datetime], str] = {}

    def _tick(self) -> datetime:
        self.clock = self.clock + timedelta(seconds=1)
        return self.clock

    def _in_bounds(self, rec_id: str, occ_start: datetime) -> bool:
        return _in_effective_bounds(
            occ_start, self.bounds_start[rec_id], self.effective_end[rec_id]
        )

    @precondition(lambda self: len(self.timeline.recurrences) < 4)
    @rule(
        anchor_days=st.integers(min_value=0, max_value=1800),
        period=st.sampled_from(_PERIODIC_PERIODS),
        duration=st.sampled_from(_RECURRENCE_DURATIONS),
        start_mode=st.sampled_from(("none", "anchor", "second")),
        end_offset=st.one_of(st.none(), st.integers(min_value=3, max_value=8)),
    )
    def add_periodic_recurrence(
        self,
        anchor_days: int,
        period: timedelta,
        duration: timedelta,
        start_mode: str,
        end_offset: int | None,
    ) -> None:
        self.rec_seq += 1
        anchor = datetime(2020, 1, 1, 9, 0, 0, tzinfo=UTC) + timedelta(days=anchor_days)
        rule_obj = PeriodicRule(anchor=anchor, period=period)

        lower: datetime | None = None
        if start_mode == "anchor":
            lower = anchor
        elif start_mode == "second":
            lower = anchor + period

        upper: datetime | None = None if end_offset is None else anchor + end_offset * period
        if lower is not None and upper is not None and upper < lower:
            upper = lower

        self.timeline, rec = add_recurrence(
            self.timeline,
            label=f"periodic-{self.rec_seq}",
            rule=rule_obj,
            duration=duration,
            bounds=RecurrenceBounds(start=lower, end=upper),
            at=self._tick(),
        )
        start_index = -1 if lower is None else 0
        self.grids[rec.id] = [anchor + i * period for i in range(start_index, start_index + 10)]
        self.bounds_start[rec.id] = lower
        self.effective_end[rec.id] = upper

    @precondition(lambda self: len(self.timeline.recurrences) < 4)
    @rule(
        rule_obj=calendar_rules(),
        duration=st.sampled_from(_RECURRENCE_DURATIONS),
        has_start=st.booleans(),
        has_end=st.booleans(),
        data=st.data(),
    )
    def add_calendar_recurrence(
        self,
        rule_obj: CalendarRule,
        duration: timedelta,
        has_start: bool,
        has_end: bool,
        data: st.DataObject,
    ) -> None:
        grid = _sample_calendar_grid(rule_obj, count=10)
        if not grid:
            return
        self.rec_seq += 1

        start_idx = 0
        lower: datetime | None = None
        if has_start:
            start_idx = data.draw(st.integers(min_value=0, max_value=min(2, len(grid) - 1)))
            lower = grid[start_idx]

        upper: datetime | None = None
        if has_end:
            end_idx = data.draw(st.integers(min_value=start_idx, max_value=len(grid) - 1))
            upper = grid[end_idx]

        self.timeline, rec = add_recurrence(
            self.timeline,
            label=f"calendar-{self.rec_seq}",
            rule=rule_obj,
            duration=duration,
            bounds=RecurrenceBounds(start=lower, end=upper),
            at=self._tick(),
        )
        self.grids[rec.id] = grid
        self.bounds_start[rec.id] = lower
        self.effective_end[rec.id] = upper

    @precondition(lambda self: bool(self.timeline.recurrences))
    @rule(data=st.data())
    def cancel_occurrence(self, data: st.DataObject) -> None:
        rec = data.draw(st.sampled_from(self.timeline.recurrences))
        occ_start = data.draw(st.sampled_from(self.grids[rec.id]))

        self.timeline, report = record_exception(
            self.timeline,
            recurrence_id=rec.id,
            occurrence_start=occ_start,
            kind="cancelled",
            because="cancelled in stateful test",
            at=self._tick(),
        )
        if self._in_bounds(rec.id, occ_start):
            assert report.refused is None
            assert report.exception is not None
            assert report.exception.kind == "cancelled"
            assert report.exception.moved_to is None
            self.exceptions[(rec.id, occ_start)] = ("cancelled", None)
        else:
            assert report.refused is not None
            assert report.exception is None

    @precondition(lambda self: bool(self.timeline.recurrences))
    @rule(
        data=st.data(),
        shift_hours=st.one_of(
            st.integers(min_value=-48, max_value=-1),
            st.integers(min_value=1, max_value=48),
        ),
    )
    def move_occurrence(self, data: st.DataObject, shift_hours: int) -> None:
        rec = data.draw(st.sampled_from(self.timeline.recurrences))
        occ_start = data.draw(st.sampled_from(self.grids[rec.id]))
        moved_to = occ_start + timedelta(hours=shift_hours)

        self.timeline, report = record_exception(
            self.timeline,
            recurrence_id=rec.id,
            occurrence_start=occ_start,
            kind="moved",
            moved_to=moved_to,
            because="moved in stateful test",
            at=self._tick(),
        )
        if self._in_bounds(rec.id, occ_start):
            assert report.refused is None
            assert report.exception is not None
            assert report.exception.kind == "moved"
            assert report.exception.moved_to == moved_to
            self.exceptions[(rec.id, occ_start)] = ("moved", moved_to)
        else:
            assert report.refused is not None
            assert report.exception is None

    @precondition(lambda self: bool(self.timeline.recurrences))
    @rule(
        data=st.data(),
        mode=st.sampled_from(("reopen", "grid_point", "before_start")),
    )
    def end_recurrence_rule(self, data: st.DataObject, mode: str) -> None:
        rec = data.draw(st.sampled_from(self.timeline.recurrences))
        grid = self.grids[rec.id]
        ends_at: datetime | None
        if mode == "reopen":
            ends_at = None
        elif mode == "before_start":
            ends_at = grid[0] - timedelta(days=1)
        else:
            ends_at = data.draw(st.sampled_from(grid))

        self.timeline, report = end_recurrence(
            self.timeline,
            recurrence_id=rec.id,
            ends_at=ends_at,
            because=f"bound update ({mode})",
            at=self._tick(),
        )
        assert report.refused is None
        assert report.effective_end == ends_at
        self.effective_end[rec.id] = ends_at

    @precondition(lambda self: bool(self.timeline.recurrences))
    @rule(data=st.data())
    def materialise_occurrence(self, data: st.DataObject) -> None:
        rec = data.draw(st.sampled_from(self.timeline.recurrences))
        occ_start = data.draw(st.sampled_from(self.grids[rec.id]))

        in_bounds = self._in_bounds(rec.id, occ_start)
        exc = self.exceptions.get((rec.id, occ_start))
        is_cancelled = exc is not None and exc[0] == "cancelled"
        key = (rec.id, occ_start)
        was_materialised = key in self.materialised
        tp_count_before = len(self.timeline.timepoints)

        self.timeline, report = materialise(
            self.timeline,
            recurrence_id=rec.id,
            occurrence_start=occ_start,
        )

        if not in_bounds or is_cancelled:
            assert report.refused is not None
            assert report.timepoint_id is None
            assert not report.created
            assert len(self.timeline.timepoints) == tp_count_before
            return

        assert report.refused is None
        assert report.timepoint_id is not None
        if was_materialised:
            assert not report.created
            assert report.timepoint_id == self.materialised[key]
            assert len(self.timeline.timepoints) == tp_count_before
        else:
            assert report.created
            assert len(self.timeline.timepoints) == tp_count_before + 1
            self.materialised[key] = report.timepoint_id

            # Immediate second call verifies idempotence on (recurrence_id, occurrence_start).
            self.timeline, repeat_report = materialise(
                self.timeline,
                recurrence_id=rec.id,
                occurrence_start=occ_start,
            )
            assert repeat_report.refused is None
            assert not repeat_report.created
            assert repeat_report.timepoint_id == report.timepoint_id
            assert len(self.timeline.timepoints) == tp_count_before + 1

    @invariant()
    def recurrence_invariants(self) -> None:
        # Materialised timepoint IDs are globally unique across all (rec_id, occurrence_start).
        all_tp_ids = list(self.materialised.values())
        assert len(all_tp_ids) == len(set(all_tp_ids))

        for rec in self.timeline.recurrences:
            grid = self.grids[rec.id]
            lower = self.bounds_start[rec.id]
            upper = self.effective_end[rec.id]

            # 1. At most one stored exception per (recurrence_id, occurrence_start).
            exc_starts = [exc.occurrence_start for exc in rec.exceptions]
            assert len(exc_starts) == len(set(exc_starts))
            stored_exc_map = {
                exc.occurrence_start: (exc.kind, exc.moved_to) for exc in rec.exceptions
            }
            expected_exc_map = {
                occ_start: val for (rid, occ_start), val in self.exceptions.items() if rid == rec.id
            }
            assert stored_exc_map == expected_exc_map
            assert rec.effective_end == upper

            # 2. Materialised timepoint IDs remain stable and unique per key.
            actual_mat = materialised_ids(self.timeline, rec.id)
            expected_mat = {
                occ_start: tp_id
                for (rid, occ_start), tp_id in self.materialised.items()
                if rid == rec.id
            }
            assert actual_mat == expected_mat
            for occ_start, tp_id in expected_mat.items():
                tp = materialised_timepoint(
                    self.timeline,
                    recurrence_id=rec.id,
                    occurrence_start=occ_start,
                )
                assert tp is not None
                assert tp.id == tp_id

            # 3. occurrences_in_window(..., include_cancelled=False) respects bounds & exceptions.
            w_start = grid[0] - timedelta(seconds=1)
            w_end = grid[-1] + timedelta(seconds=1)
            window = occurrences_in_window(
                rec,
                window_start=w_start,
                window_end=w_end,
                include_cancelled=False,
            )
            prev_occ_start: datetime | None = None
            for occ in window.occurrences:
                assert not occ.cancelled
                assert w_start <= occ.occurrence_start <= w_end
                assert _in_effective_bounds(occ.occurrence_start, lower, upper)
                exc_info = expected_exc_map.get(occ.occurrence_start)
                assert exc_info is None or exc_info[0] != "cancelled"
                if exc_info is not None and exc_info[0] == "moved":
                    assert occ.moved
                    assert occ.start == exc_info[1]
                else:
                    assert not occ.moved
                    assert occ.start == occ.occurrence_start
                expected_end = None if rec.duration == timedelta(0) else occ.start + rec.duration
                assert occ.end == expected_end
                if prev_occ_start is not None:
                    assert occ.occurrence_start > prev_occ_start
                prev_occ_start = occ.occurrence_start

            # Preview also excludes cancelled occurrences and stays inside effective bounds.
            for occ in preview(rec, count=5):
                assert not occ.cancelled
                assert _in_effective_bounds(occ.occurrence_start, lower, upper)
                exc_info = expected_exc_map.get(occ.occurrence_start)
                assert exc_info is None or exc_info[0] != "cancelled"

            # 4. nearest_occurrence and next_occurrence never return cancelled occurrences.
            probes = [
                grid[0] - timedelta(seconds=1),
                grid[len(grid) // 2],
                grid[-1] + timedelta(seconds=1),
                *(
                    occ_start
                    for occ_start, (kind, _) in expected_exc_map.items()
                    if kind == "cancelled"
                ),
            ]
            for probe in probes:
                nearest = nearest_occurrence(rec, probe, include_cancelled=False)
                if nearest is not None:
                    assert not nearest.cancelled
                    assert _in_effective_bounds(nearest.occurrence_start, lower, upper)
                    exc_info = expected_exc_map.get(nearest.occurrence_start)
                    assert exc_info is None or exc_info[0] != "cancelled"

                nxt = next_occurrence(rec, probe, include_cancelled=False)
                if nxt is not None:
                    assert not nxt.cancelled
                    assert nxt.occurrence_start > probe
                    assert _in_effective_bounds(nxt.occurrence_start, lower, upper)
                    exc_info = expected_exc_map.get(nxt.occurrence_start)
                    assert exc_info is None or exc_info[0] != "cancelled"


# --- 3. Node Lifecycle State Machine ---


class NodeLifecycleStateMachine(RuleBasedStateMachine):
    """Stateful model verifying was_active_at across retire/restore cycles."""

    def __init__(self) -> None:
        super().__init__()
        self.created_at = datetime(2025, 1, 1, tzinfo=UTC)
        self.clock = self.created_at
        self.node: EpistemicNode = Topic(content="Saint Petersburg", created_at=self.created_at)
        # Reference model: list of half-open active intervals [start, end) (end=None means open).
        self.active_intervals: list[tuple[datetime, datetime | None]] = [(self.created_at, None)]
        self.boundaries: list[datetime] = [self.created_at]
        self.retirements_count = 0

    @initialize(
        node_kind=st.sampled_from(("topic", "fact", "inference")),
        start_offset_days=st.integers(min_value=0, max_value=3650),
    )
    def init_node(self, node_kind: str, start_offset_days: int) -> None:
        self.created_at = datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=start_offset_days)
        self.clock = self.created_at
        self.node = _make_node(node_kind, self.created_at)
        self.active_intervals = [(self.created_at, None)]
        self.boundaries = [self.created_at]
        self.retirements_count = 0

    @precondition(lambda self: self.node.status is NodeStatus.ACTIVE)
    @rule(
        delta_seconds=st.integers(min_value=1, max_value=86_400),
        because=st.sampled_from(_RETIREMENT_STATUSES),
        has_counterpart=st.booleans(),
    )
    def retire(
        self,
        delta_seconds: int,
        because: NodeStatus,
        has_counterpart: bool,
    ) -> None:
        self.clock = self.clock + timedelta(seconds=delta_seconds)
        prev_lifecycle = list(self.node.lifecycle)
        counterpart = None if because is NodeStatus.ARCHIVED or not has_counterpart else "node-next"

        new_lifecycle = with_retirement(
            self.node.lifecycle,
            at=self.clock,
            because=because,
            counterpart=counterpart,
        )
        # Input list is never mutated.
        assert self.node.lifecycle == prev_lifecycle

        self.node = self.node.model_copy(
            update={
                "status": because,
                "superseded_at": self.clock,
                "lifecycle": new_lifecycle,
            }
        )
        open_start, open_end = self.active_intervals[-1]
        assert open_end is None
        self.active_intervals[-1] = (open_start, self.clock)
        self.boundaries.append(self.clock)
        self.retirements_count += 1

    @precondition(lambda self: self.node.status is not NodeStatus.ACTIVE)
    @rule(delta_seconds=st.integers(min_value=1, max_value=86_400))
    def restore(self, delta_seconds: int) -> None:
        self.clock = self.clock + timedelta(seconds=delta_seconds)
        prev_lifecycle = list(self.node.lifecycle)

        new_lifecycle = with_return(self.node.lifecycle, at=self.clock)
        assert self.node.lifecycle == prev_lifecycle

        self.node = self.node.model_copy(
            update={
                "status": NodeStatus.ACTIVE,
                "superseded_at": None,
                "lifecycle": new_lifecycle,
            }
        )
        self.active_intervals.append((self.clock, None))
        self.boundaries.append(self.clock)

    @rule(
        edge_offset_seconds=st.integers(min_value=1, max_value=86_400),
        tz_mode=st.sampled_from(("utc", "naive", "offset")),
    )
    def query_at(self, edge_offset_seconds: int, tz_mode: str) -> None:
        probes: list[datetime] = [
            self.created_at - timedelta(seconds=edge_offset_seconds),
            self.created_at - timedelta(microseconds=1),
            self.clock + timedelta(microseconds=1),
            self.clock + timedelta(seconds=edge_offset_seconds),
        ]
        # Exact boundary points and 1us either side of every transition.
        for boundary in self.boundaries:
            probes.append(boundary - timedelta(microseconds=1))
            probes.append(boundary)
            probes.append(boundary + timedelta(microseconds=1))
        # Strict midpoints inside every active and retired spell.
        for left, right in zip(self.boundaries, self.boundaries[1:], strict=False):
            probes.append(left + (right - left) // 2)

        for probe_utc in probes:
            probe = _format_moment(probe_utc, tz_mode)
            expected = _model_active_at(self.active_intervals, probe)
            actual = was_active_at(self.node, probe)
            assert actual is expected

    @invariant()
    def lifecycle_invariants(self) -> None:
        episodes = self.node.lifecycle
        assert len(episodes) == self.retirements_count

        # Timestamps across episodes are strictly increasing and after created_at.
        cursor = self.created_at
        for idx, episode in enumerate(episodes):
            assert episode.retired_at > cursor
            cursor = episode.retired_at
            if idx < len(episodes) - 1:
                assert episode.restored_at is not None
                assert episode.restored_at > cursor
                cursor = episode.restored_at
            elif episode.restored_at is not None:
                assert episode.restored_at > cursor
                cursor = episode.restored_at

        if self.node.status is NodeStatus.ACTIVE:
            assert self.node.superseded_at is None
            assert all(ep.restored_at is not None for ep in episodes)
            assert was_active_at(self.node, self.clock) is True
            # Closing when already active is a no-op.
            assert with_return(episodes, at=self.clock + timedelta(seconds=1)) == episodes
        else:
            assert episodes
            assert episodes[-1].restored_at is None
            assert self.node.superseded_at == episodes[-1].retired_at
            assert was_active_at(self.node, self.clock) is False

        assert was_active_at(self.node, self.created_at - timedelta(microseconds=1)) is False


TestTimelineOrdering = TimelineOrderingStateMachine.TestCase
TestTimelineOrdering.settings = _STATEFUL_SETTINGS

TestRecurrenceLifecycle = RecurrenceLifecycleStateMachine.TestCase
TestRecurrenceLifecycle.settings = _STATEFUL_SETTINGS

TestNodeLifecycle = NodeLifecycleStateMachine.TestCase
TestNodeLifecycle.settings = _STATEFUL_SETTINGS
