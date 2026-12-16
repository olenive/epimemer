"""Hypothesis property tests for recurrences and timeline queries.

Tests `epimemer.pipelines.timeline.recurrence` and `epimemer.pipelines.timeline.functions`.
"""

import re
from datetime import UTC, datetime, timedelta, timezone
from itertools import islice

from dateutil.rrule import rrulestr
from hypothesis import given
from hypothesis import strategies as st

from epimemer.core.types import (
    CalendarRule,
    PeriodicRule,
    Recurrence,
    RecurrenceException,
    Timeline,
    Timepoint,
)
from epimemer.pipelines.timeline.functions import find_nearest, get_in_range
from epimemer.pipelines.timeline.recurrence import (
    Occurrence,
    materialise,
    nearest_occurrence,
    next_occurrence,
    occurrences_in_window,
)
from tests.strategies import datetimes_utc, recurrences, timelines


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _sample_grid_utc(rule: PeriodicRule | CalendarRule, count: int = 12) -> list[datetime]:
    if isinstance(rule, PeriodicRule):
        anchor = _as_utc(rule.anchor)
        return [anchor + i * rule.period for i in range(count)]
    return [_as_utc(dt) for dt in islice(rrulestr(rule.rrule), count)]


def _apply_exception(rec: Recurrence, grid_utc: datetime) -> Occurrence:
    matched: RecurrenceException | None = None
    for exc in rec.exceptions:
        if _as_utc(exc.occurrence_start) == grid_utc:
            matched = exc
    start = grid_utc
    cancelled = False
    moved = False
    if matched is not None and matched.kind == "cancelled":
        cancelled = True
    elif matched is not None and matched.moved_to is not None:
        start = matched.moved_to
        moved = True
    return Occurrence(
        recurrence_id=rec.id,
        occurrence_start=grid_utc,
        start=start,
        end=None if rec.duration == timedelta(0) else start + rec.duration,
        cancelled=cancelled,
        moved=moved,
    )


def _oracle_nearest(
    rec: Recurrence,
    target: datetime,
    *,
    include_cancelled: bool = False,
) -> Occurrence | None:
    """Brute-force reference implementation of `nearest_occurrence`."""
    target_utc = _as_utc(target)
    lower = None if rec.bounds.start is None else _as_utc(rec.bounds.start)
    upper = None if rec.effective_end is None else _as_utc(rec.effective_end)
    if lower is not None and upper is not None and lower > upper:
        return None

    candidates: list[Occurrence] = []
    if isinstance(rec.rule, PeriodicRule):
        anchor = _as_utc(rec.rule.anchor)
        period = rec.rule.period
        margin = len(rec.exceptions) + 4
        centers = [(target_utc - anchor) // period]
        if lower is not None:
            centers.append((lower - anchor) // period)
        if upper is not None:
            centers.append((upper - anchor) // period)
        indices = {k for center in centers for k in range(center - margin, center + margin + 1)}
        for k in sorted(indices):
            grid_pt = anchor + k * period
            if lower is not None and grid_pt < lower:
                continue
            if upper is not None and grid_pt > upper:
                continue
            occ = _apply_exception(rec, grid_pt)
            if include_cancelled or not occ.cancelled:
                candidates.append(occ)
    else:
        for raw_dt in rrulestr(rec.rule.rrule):
            grid_pt = _as_utc(raw_dt)
            if lower is not None and grid_pt < lower:
                continue
            if upper is not None and grid_pt > upper:
                break
            occ = _apply_exception(rec, grid_pt)
            if not include_cancelled and occ.cancelled:
                continue
            candidates.append(occ)
            if occ.occurrence_start > target_utc:
                break

    if not candidates:
        return None
    return min(
        candidates,
        key=lambda occ: (abs(occ.occurrence_start - target_utc), occ.occurrence_start),
    )


def _make_naive_recurrence(rec: Recurrence) -> Recurrence:
    """Return an equivalent Recurrence whose rule clock and bounds are naive."""
    rule: PeriodicRule | CalendarRule
    if isinstance(rec.rule, PeriodicRule):
        rule = PeriodicRule(
            anchor=_as_utc(rec.rule.anchor).replace(tzinfo=None), period=rec.rule.period
        )
    else:
        naive_rrule = re.sub(r"(\d{8}T\d{6})Z", r"\1", rec.rule.rrule)
        rule = CalendarRule(rrule=naive_rrule)
    bounds = rec.bounds.model_copy(
        update={
            "start": None
            if rec.bounds.start is None
            else _as_utc(rec.bounds.start).replace(tzinfo=None),
            "end": None if rec.bounds.end is None else _as_utc(rec.bounds.end).replace(tzinfo=None),
        }
    )
    bound_changes = [
        bc.model_copy(
            update={
                "ends_at": None if bc.ends_at is None else _as_utc(bc.ends_at).replace(tzinfo=None)
            }
        )
        for bc in rec.bound_changes
    ]
    return rec.model_copy(
        update={
            "rule": rule,
            "bounds": bounds,
            "bound_changes": bound_changes,
        }
    )


@st.composite
def _fixed_offsets(draw: st.DrawFn) -> timezone:
    quarter_hours = draw(st.integers(min_value=-48, max_value=56))
    minutes = 60 if quarter_hours == 0 else quarter_hours * 15
    return timezone(timedelta(minutes=minutes))


@st.composite
def _recurrence_with_target(
    draw: st.DrawFn,
    allow_exceptions: bool = True,
) -> tuple[Recurrence, datetime]:
    rec = draw(recurrences(allow_exceptions=allow_exceptions))
    grid = _sample_grid_utc(rec.rule, count=12)
    choice = draw(st.sampled_from(("exact", "midpoint", "offset")))
    if choice == "exact":
        target = draw(st.sampled_from(grid))
    elif choice == "midpoint" and len(grid) >= 2:
        idx = draw(st.integers(min_value=0, max_value=len(grid) - 2))
        target = grid[idx] + (grid[idx + 1] - grid[idx]) // 2
    else:
        base = draw(st.sampled_from(grid))
        shift = draw(st.timedeltas(min_value=-timedelta(days=60), max_value=timedelta(days=60)))
        target = base + shift
    return rec, target


# --- nearest_occurrence oracle ---


@given(
    pair=_recurrence_with_target(allow_exceptions=True),
    include_cancelled=st.booleans(),
)
def test_nearest_occurrence_matches_oracle(
    pair: tuple[Recurrence, datetime],
    include_cancelled: bool,
) -> None:
    rec, target = pair
    actual = nearest_occurrence(rec, target, include_cancelled=include_cancelled)
    expected = _oracle_nearest(rec, target, include_cancelled=include_cancelled)
    assert actual == expected


@given(pair=_recurrence_with_target(allow_exceptions=False))
def test_nearest_occurrence_without_exceptions_matches_oracle(
    pair: tuple[Recurrence, datetime],
) -> None:
    rec, target = pair
    assert nearest_occurrence(rec, target) == _oracle_nearest(rec, target)


# --- occurrences_in_window pagination invariance ---


@given(
    rec=recurrences(allow_exceptions=True),
    cap=st.integers(min_value=1, max_value=6),
    include_cancelled=st.booleans(),
    data=st.data(),
)
def test_occurrences_in_window_pagination_invariance(
    rec: Recurrence,
    cap: int,
    include_cancelled: bool,
    data: st.DataObject,
) -> None:
    grid = _sample_grid_utc(rec.rule, count=12)
    start_idx = data.draw(st.integers(min_value=0, max_value=max(0, len(grid) - 1)))
    end_idx = data.draw(st.integers(min_value=start_idx, max_value=max(0, len(grid) - 1)))
    window_start = grid[start_idx] - timedelta(hours=1)
    window_end = grid[end_idx] + timedelta(hours=1)

    uncapped = occurrences_in_window(
        rec,
        window_start=window_start,
        window_end=window_end,
        cap=500,
        include_cancelled=include_cancelled,
    )
    assert not uncapped.truncated

    paginated: list[Occurrence] = []
    cursor = window_start
    for _ in range(50):
        page = occurrences_in_window(
            rec,
            window_start=cursor,
            window_end=window_end,
            cap=cap,
            include_cancelled=include_cancelled,
        )
        assert len(page.occurrences) <= cap
        paginated.extend(page.occurrences)
        if not page.truncated:
            break
        assert page.covered_end is not None
        next_cursor = page.covered_end + timedelta(microseconds=1)
        assert next_cursor > cursor
        cursor = next_cursor
    else:
        raise AssertionError("pagination did not terminate within 50 pages")

    assert paginated == uncapped.occurrences
    # No duplicates and strictly increasing occurrence_start.
    starts = [occ.occurrence_start for occ in paginated]
    assert starts == sorted(set(starts))


# --- materialise idempotence and refusals ---


@given(rec=recurrences(allow_exceptions=True), data=st.data())
def test_materialise_idempotent_and_refuses_cancelled_and_off_grid(
    rec: Recurrence,
    data: st.DataObject,
) -> None:
    grid = _sample_grid_utc(rec.rule, count=12)
    lower = None if rec.bounds.start is None else _as_utc(rec.bounds.start)
    upper = None if rec.effective_end is None else _as_utc(rec.effective_end)
    in_bounds = [
        pt for pt in grid if (lower is None or pt >= lower) and (upper is None or pt <= upper)
    ]

    tl = Timeline(id="tl-rec", name="recurrence timeline", recurrences=[rec])
    cancelled_starts = {
        _as_utc(exc.occurrence_start) for exc in rec.exceptions if exc.kind == "cancelled"
    }
    valid_starts = [pt for pt in in_bounds if pt not in cancelled_starts]

    if valid_starts:
        chosen = data.draw(st.sampled_from(valid_starts))
        tl1, rep1 = materialise(tl, recurrence_id=rec.id, occurrence_start=chosen)
        assert rep1.refused is None
        assert rep1.created is True
        assert rep1.timepoint_id is not None
        assert len(tl1.timepoints) == 1

        tl2, rep2 = materialise(tl1, recurrence_id=rec.id, occurrence_start=chosen)
        assert rep2.refused is None
        assert rep2.created is False
        assert rep2.timepoint_id == rep1.timepoint_id
        assert tl2 == tl1

        # Naive input for the same occurrence is also idempotent.
        tl3, rep3 = materialise(
            tl2, recurrence_id=rec.id, occurrence_start=chosen.replace(tzinfo=None)
        )
        assert rep3.refused is None
        assert rep3.created is False
        assert rep3.timepoint_id == rep1.timepoint_id
        assert tl3 == tl2

    if cancelled_starts:
        cancelled_pt = data.draw(st.sampled_from(sorted(cancelled_starts)))
        tl_after, rep_cancelled = materialise(
            tl, recurrence_id=rec.id, occurrence_start=cancelled_pt
        )
        assert rep_cancelled.refused is not None
        assert rep_cancelled.created is False
        assert rep_cancelled.timepoint_id is None
        assert tl_after == tl

    # Off-grid start: 1 second after a grid point cannot be on any rule generated here
    # because periodic periods are >= 1 minute and calendar rules are >= DAILY.
    off_grid = grid[0] + timedelta(seconds=1)
    tl_off, rep_off = materialise(tl, recurrence_id=rec.id, occurrence_start=off_grid)
    assert rep_off.refused is not None
    assert rep_off.created is False
    assert rep_off.timepoint_id is None
    assert tl_off == tl


# --- Naive vs UTC/aware clock invariance ---


@given(
    pair=_recurrence_with_target(allow_exceptions=True),
    offset=_fixed_offsets(),
    include_cancelled=st.booleans(),
)
def test_recurrence_naive_vs_aware_clock_invariance(
    pair: tuple[Recurrence, datetime],
    offset: timezone,
    include_cancelled: bool,
) -> None:
    utc_rec, target_utc = pair
    naive_rec = _make_naive_recurrence(utc_rec)
    target_naive = target_utc.replace(tzinfo=None)
    target_offset = target_utc.astimezone(offset)

    # nearest_occurrence
    n_utc = nearest_occurrence(utc_rec, target_utc, include_cancelled=include_cancelled)
    assert nearest_occurrence(utc_rec, target_naive, include_cancelled=include_cancelled) == n_utc
    assert nearest_occurrence(utc_rec, target_offset, include_cancelled=include_cancelled) == n_utc
    assert nearest_occurrence(naive_rec, target_utc, include_cancelled=include_cancelled) == n_utc
    assert nearest_occurrence(naive_rec, target_naive, include_cancelled=include_cancelled) == n_utc
    assert (
        nearest_occurrence(naive_rec, target_offset, include_cancelled=include_cancelled) == n_utc
    )

    # next_occurrence
    nx_utc = next_occurrence(utc_rec, target_utc, include_cancelled=include_cancelled)
    assert next_occurrence(utc_rec, target_naive, include_cancelled=include_cancelled) == nx_utc
    assert next_occurrence(utc_rec, target_offset, include_cancelled=include_cancelled) == nx_utc
    assert next_occurrence(naive_rec, target_utc, include_cancelled=include_cancelled) == nx_utc
    assert next_occurrence(naive_rec, target_naive, include_cancelled=include_cancelled) == nx_utc
    assert next_occurrence(naive_rec, target_offset, include_cancelled=include_cancelled) == nx_utc

    # occurrences_in_window
    win_start = target_utc - timedelta(days=30)
    win_end = target_utc + timedelta(days=90)
    w_utc = occurrences_in_window(
        utc_rec,
        window_start=win_start,
        window_end=win_end,
        include_cancelled=include_cancelled,
    )
    for rec_variant in (utc_rec, naive_rec):
        for ws, we in (
            (win_start, win_end),
            (win_start.replace(tzinfo=None), win_end.replace(tzinfo=None)),
            (win_start.astimezone(offset), win_end.astimezone(offset)),
        ):
            w_other = occurrences_in_window(
                rec_variant,
                window_start=ws,
                window_end=we,
                include_cancelled=include_cancelled,
            )
            assert w_other.occurrences == w_utc.occurrences
            assert w_other.truncated == w_utc.truncated
            assert w_other.covered_start == w_utc.covered_start
            assert w_other.covered_end == w_utc.covered_end


# --- functions.get_in_range and functions.find_nearest oracles ---


def _linear_get_in_range(tl: Timeline, start: datetime, end: datetime) -> list[Timepoint]:
    dated = sorted(
        (tp for tp in tl.timepoints if tp.start is not None),
        key=lambda tp: tp.start,
    )
    return [
        tp
        for tp in dated
        if tp.start is not None
        and tp.start <= end
        and (tp.end if tp.end is not None else tp.start) >= start
    ]


@given(
    tl=timelines(max_points=12, allow_vague=True, allow_intervals=True),
    a=datetimes_utc(),
    b=datetimes_utc(),
)
def test_get_in_range_matches_linear_scan_oracle(
    tl: Timeline,
    a: datetime,
    b: datetime,
) -> None:
    start, end = (a, b) if a <= b else (b, a)
    actual = get_in_range(tl, start, end)
    expected = _linear_get_in_range(tl, start, end)
    assert actual == expected
    assert all(tp.start is not None for tp in actual)


@given(
    tl=timelines(max_points=12, allow_vague=True, allow_intervals=True),
    target=datetimes_utc(),
    k=st.integers(min_value=0, max_value=15),
)
def test_find_nearest_matches_linear_scan_oracle(
    tl: Timeline,
    target: datetime,
    k: int,
) -> None:
    actual = find_nearest(tl, target, k=k)
    concrete = [tp for tp in tl.timepoints if tp.start is not None]
    expected_count = min(k, len(concrete))

    assert len(actual) == expected_count
    assert all(tp.start is not None for tp in actual)
    # No duplicate points returned.
    assert len({tp.id for tp in actual}) == len(actual)

    actual_distances = [abs(tp.start - target) for tp in actual if tp.start is not None]
    oracle_distances = sorted(abs(tp.start - target) for tp in concrete if tp.start is not None)[
        :expected_count
    ]
    assert actual_distances == oracle_distances


@given(
    interval_start=datetimes_utc(min_year=1, max_year=30),
    interval_span=st.timedeltas(min_value=timedelta(days=365), max_value=timedelta(days=365 * 40)),
    q_a=datetimes_utc(min_year=1, max_year=30),
    q_b=datetimes_utc(min_year=1, max_year=30),
)
def test_get_in_range_early_historical_dates_matches_oracle(
    interval_start: datetime,
    interval_span: timedelta,
    q_a: datetime,
    q_b: datetime,
) -> None:
    """Valid first-century dates with multi-year intervals must not overflow `datetime.min`."""
    start, end = (q_a, q_b) if q_a <= q_b else (q_b, q_a)
    tp = Timepoint(id="tp-ancient", start=interval_start, end=interval_start + interval_span)
    tl = Timeline(id="tl-ancient", name="ancient", timepoints=[tp])
    assert get_in_range(tl, start, end) == _linear_get_in_range(tl, start, end)
