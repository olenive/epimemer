"""Hypothesis property tests for valid-time intervals and comparisons (`epimemer.core.temporal`)."""

from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from epimemer.core.temporal import (
    ImpreciseInstant,
    IntervalBasis,
    NamedInstant,
    PreciseInstant,
    TemporalRelation,
    UnboundedInstant,
    UnknownInstant,
    ValidityInterval,
    ValidityVerdict,
    assertions_are_disjoint,
    compare_intervals,
    interval_inconsistency,
    merged_validity,
    validity_at,
)
from tests.strategies import datetimes_utc, validity_intervals

_CLOCK_IDS: tuple[str | None, ...] = (None, "tl-a", "tl-b", "tl-c")
_OPPOSITE_RELATION: dict[TemporalRelation, TemporalRelation] = {
    TemporalRelation.BEFORE: TemporalRelation.AFTER,
    TemporalRelation.AFTER: TemporalRelation.BEFORE,
    TemporalRelation.OVERLAP: TemporalRelation.OVERLAP,
    TemporalRelation.UNKNOWN: TemporalRelation.UNKNOWN,
}


@st.composite
def _fixed_offsets(draw: st.DrawFn) -> timezone:
    quarter_hours = draw(st.integers(min_value=-48, max_value=56))
    minutes = 60 if quarter_hours == 0 else quarter_hours * 15
    return timezone(timedelta(minutes=minutes))


@st.composite
def _same_clock_interval_pair(
    draw: st.DrawFn,
) -> tuple[ValidityInterval, ValidityInterval, str | None]:
    tl = draw(st.sampled_from(_CLOCK_IDS))
    a = draw(validity_intervals(timeline_ids=[tl]))
    b = draw(validity_intervals(timeline_ids=[tl]))
    return a, b, tl


@st.composite
def _distinct_clock_interval_pair(
    draw: st.DrawFn,
) -> tuple[ValidityInterval, ValidityInterval]:
    tl_a, tl_b = draw(
        st.lists(st.sampled_from(_CLOCK_IDS), min_size=2, max_size=2, unique=True),
    )
    a = draw(validity_intervals(timeline_ids=[tl_a]))
    b = draw(validity_intervals(timeline_ids=[tl_b]))
    return a, b


@st.composite
def _interval_holding_at(
    draw: st.DrawFn,
    moment: datetime,
    timeline_id: str | None,
) -> ValidityInterval:
    """Construct a valid ValidityInterval that provably holds at `moment`.

    Covers all four ways an interval can guarantee holding at `moment`:
    endpoint-bounded, start-plus-witness, witness-plus-end, and exact witness.
    """
    mode = draw(st.sampled_from(("endpoints", "start_witness", "witness_end", "exact_witness")))
    basis = draw(st.sampled_from(list(IntervalBasis)))

    start: ImpreciseInstant
    end: ImpreciseInstant
    witnessed_at: ImpreciseInstant | None

    if mode == "endpoints":
        start_kind = draw(st.sampled_from(("precise", "unbounded")))
        end_kind = draw(st.sampled_from(("precise", "unbounded")))
        start_dt: datetime | None = None
        end_dt: datetime | None = None
        if start_kind == "precise":
            delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
            start_dt = moment - delta
            start = PreciseInstant(at=start_dt)
        else:
            start = UnboundedInstant()
        if end_kind == "precise":
            delta = draw(
                st.timedeltas(
                    min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 5)
                )
            )
            end_dt = moment + delta
            end = PreciseInstant(at=end_dt)
        else:
            end = UnboundedInstant()

        w_kind = draw(st.sampled_from(("none", "precise", "unknown")))
        if w_kind == "none":
            witnessed_at = None
        elif w_kind == "unknown":
            witnessed_at = UnknownInstant()
        else:
            lo = start_dt if start_dt is not None else moment - timedelta(days=365)
            hi = end_dt if end_dt is not None else moment + timedelta(days=365)
            span_us = (hi - lo) // timedelta(microseconds=1)
            offset_us = draw(st.integers(min_value=0, max_value=span_us - 1))
            witnessed_at = PreciseInstant(at=lo + timedelta(microseconds=offset_us))

    elif mode == "start_witness":
        start_kind = draw(st.sampled_from(("precise", "unbounded")))
        if start_kind == "precise":
            delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
            start = PreciseInstant(at=moment - delta)
        else:
            start = UnboundedInstant()
        w_delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
        witness_dt = moment + w_delta
        witnessed_at = PreciseInstant(at=witness_dt)
        end_kind = draw(st.sampled_from(("unknown", "named", "unbounded", "precise")))
        if end_kind == "unknown":
            end = UnknownInstant()
        elif end_kind == "named":
            end = NamedInstant(label="later")
        elif end_kind == "unbounded":
            end = UnboundedInstant()
        else:
            e_delta = draw(
                st.timedeltas(
                    min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 5)
                )
            )
            end = PreciseInstant(at=witness_dt + e_delta)

    elif mode == "witness_end":
        end_kind = draw(st.sampled_from(("precise", "unbounded")))
        if end_kind == "precise":
            delta = draw(
                st.timedeltas(
                    min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 5)
                )
            )
            end = PreciseInstant(at=moment + delta)
        else:
            end = UnboundedInstant()
        w_delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
        witness_dt = moment - w_delta
        witnessed_at = PreciseInstant(at=witness_dt)
        start_kind = draw(st.sampled_from(("unknown", "named", "unbounded", "precise")))
        if start_kind == "unknown":
            start = UnknownInstant()
        elif start_kind == "named":
            start = NamedInstant(label="earlier")
        elif start_kind == "unbounded":
            start = UnboundedInstant()
        else:
            s_delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
            start = PreciseInstant(at=witness_dt - s_delta)

    else:
        witnessed_at = PreciseInstant(at=moment)
        start_kind = draw(st.sampled_from(("unknown", "named", "unbounded", "precise")))
        end_kind = draw(st.sampled_from(("unknown", "named", "unbounded", "precise")))
        if start_kind == "unknown":
            start = UnknownInstant()
        elif start_kind == "named":
            start = NamedInstant(label="before")
        elif start_kind == "unbounded":
            start = UnboundedInstant()
        else:
            s_delta = draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 5)))
            start = PreciseInstant(at=moment - s_delta)
        if end_kind == "unknown":
            end = UnknownInstant()
        elif end_kind == "named":
            end = NamedInstant(label="after")
        elif end_kind == "unbounded":
            end = UnboundedInstant()
        else:
            e_delta = draw(
                st.timedeltas(
                    min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 5)
                )
            )
            end = PreciseInstant(at=moment + e_delta)

    return ValidityInterval(
        start=start,
        end=end,
        timeline_id=timeline_id,
        witnessed_at=witnessed_at,
        basis=basis,
    )


@st.composite
def _overlapping_pair_with_common_moment(
    draw: st.DrawFn,
) -> tuple[ValidityInterval, ValidityInterval, datetime, str | None]:
    tl = draw(st.sampled_from(_CLOCK_IDS))
    moment = draw(datetimes_utc(min_year=1950, max_year=2050))
    a = draw(_interval_holding_at(moment, tl))
    b = draw(_interval_holding_at(moment, tl))
    return a, b, moment, tl


# --- compare_intervals ---


@given(a=validity_intervals(), b=validity_intervals())
def test_compare_intervals_symmetry_any_clock(a: ValidityInterval, b: ValidityInterval) -> None:
    assert compare_intervals(b, a) is _OPPOSITE_RELATION[compare_intervals(a, b)]


@given(pair=_same_clock_interval_pair())
def test_compare_intervals_symmetry_same_clock(
    pair: tuple[ValidityInterval, ValidityInterval, str | None],
) -> None:
    a, b, _ = pair
    assert compare_intervals(b, a) is _OPPOSITE_RELATION[compare_intervals(a, b)]


@given(pair=_distinct_clock_interval_pair())
def test_compare_intervals_cross_clock_always_unknown(
    pair: tuple[ValidityInterval, ValidityInterval],
) -> None:
    a, b = pair
    assert a.timeline_id != b.timeline_id
    assert compare_intervals(a, b) is TemporalRelation.UNKNOWN
    assert compare_intervals(b, a) is TemporalRelation.UNKNOWN


@given(case=_overlapping_pair_with_common_moment())
def test_validity_at_implies_compare_intervals_overlap(
    case: tuple[ValidityInterval, ValidityInterval, datetime, str | None],
) -> None:
    a, b, moment, tl = case
    assert validity_at([a], moment, timeline_id=tl) is ValidityVerdict.VALID
    assert validity_at([b], moment, timeline_id=tl) is ValidityVerdict.VALID
    assert compare_intervals(a, b) is TemporalRelation.OVERLAP


@given(case=_overlapping_pair_with_common_moment())
def test_common_valid_moment_never_compares_before_or_after(
    case: tuple[ValidityInterval, ValidityInterval, datetime, str | None],
) -> None:
    a, b, moment, tl = case
    assert validity_at([a], moment, timeline_id=tl) is ValidityVerdict.VALID
    assert validity_at([b], moment, timeline_id=tl) is ValidityVerdict.VALID
    assert compare_intervals(a, b) not in (TemporalRelation.BEFORE, TemporalRelation.AFTER)


# --- validity_at ---


@given(
    base=st.lists(validity_intervals(), min_size=0, max_size=4),
    extra=st.lists(validity_intervals(), min_size=0, max_size=4),
    moment=datetimes_utc(),
    tl=st.sampled_from(_CLOCK_IDS),
)
def test_validity_at_monotonicity(
    base: list[ValidityInterval],
    extra: list[ValidityInterval],
    moment: datetime,
    tl: str | None,
) -> None:
    assert validity_at([], moment, timeline_id=tl) is ValidityVerdict.UNKNOWN
    before = validity_at(base, moment, timeline_id=tl)
    after = validity_at([*base, *extra], moment, timeline_id=tl)
    if before is ValidityVerdict.VALID:
        assert after is ValidityVerdict.VALID


@given(
    intervals=st.lists(validity_intervals(), min_size=0, max_size=5),
    moment=datetimes_utc(),
    offset=_fixed_offsets(),
    tl=st.sampled_from(_CLOCK_IDS),
)
def test_validity_at_naive_utc_and_offset_equivalence(
    intervals: list[ValidityInterval],
    moment: datetime,
    offset: timezone,
    tl: str | None,
) -> None:
    naive = moment.replace(tzinfo=None)
    shifted = moment.astimezone(offset)
    expected = validity_at(intervals, moment, timeline_id=tl)
    assert validity_at(intervals, naive, timeline_id=tl) is expected
    assert validity_at(intervals, shifted, timeline_id=tl) is expected


@given(
    query_tl=st.sampled_from(_CLOCK_IDS),
    moment=datetimes_utc(),
    data=st.data(),
)
def test_validity_at_clock_isolation(
    query_tl: str | None,
    moment: datetime,
    data: st.DataObject,
) -> None:
    other_clocks = [c for c in _CLOCK_IDS if c != query_tl]
    foreign = data.draw(
        st.lists(validity_intervals(timeline_ids=other_clocks), min_size=1, max_size=5)
    )
    local = data.draw(st.lists(validity_intervals(timeline_ids=[query_tl]), min_size=0, max_size=4))
    assert validity_at(foreign, moment, timeline_id=query_tl) is ValidityVerdict.UNKNOWN
    assert validity_at([*local, *foreign], moment, timeline_id=query_tl) is validity_at(
        local, moment, timeline_id=query_tl
    )


# --- assertions_are_disjoint ---


@given(
    a=st.lists(validity_intervals(), min_size=0, max_size=4),
    b=st.lists(validity_intervals(), min_size=0, max_size=4),
)
def test_assertions_are_disjoint_symmetry(
    a: list[ValidityInterval], b: list[ValidityInterval]
) -> None:
    assert assertions_are_disjoint(a, b) is assertions_are_disjoint(b, a)


@given(intervals=st.lists(validity_intervals(), min_size=0, max_size=4))
def test_assertions_are_disjoint_empty_side_always_false(
    intervals: list[ValidityInterval],
) -> None:
    assert assertions_are_disjoint([], intervals) is False
    assert assertions_are_disjoint(intervals, []) is False


@given(
    case=_overlapping_pair_with_common_moment(),
    extra_a=st.lists(validity_intervals(), min_size=0, max_size=3),
    extra_b=st.lists(validity_intervals(), min_size=0, max_size=3),
)
def test_assertions_are_disjoint_false_when_common_moment_valid(
    case: tuple[ValidityInterval, ValidityInterval, datetime, str | None],
    extra_a: list[ValidityInterval],
    extra_b: list[ValidityInterval],
) -> None:
    a_hit, b_hit, moment, tl = case
    side_a = [*extra_a, a_hit]
    side_b = [*extra_b, b_hit]
    assert validity_at(side_a, moment, timeline_id=tl) is ValidityVerdict.VALID
    assert validity_at(side_b, moment, timeline_id=tl) is ValidityVerdict.VALID
    assert assertions_are_disjoint(side_a, side_b) is False


# --- merged_validity ---


def _unique_in_order(items: list[ValidityInterval]) -> list[ValidityInterval]:
    seen: list[ValidityInterval] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen


@given(
    pool=st.lists(validity_intervals(), min_size=1, max_size=4),
    data=st.data(),
)
def test_merged_validity_deduplicates_all_inputs_preserving_order(
    pool: list[ValidityInterval],
    data: st.DataObject,
) -> None:
    kept = data.draw(st.lists(st.sampled_from(pool), min_size=0, max_size=5))
    folded = data.draw(st.lists(st.sampled_from(pool), min_size=0, max_size=5))
    result = merged_validity(kept, folded)
    expected = _unique_in_order([*kept, *folded])
    assert result == expected


@given(
    pool=st.lists(validity_intervals(), min_size=1, max_size=4),
    data=st.data(),
)
def test_merged_validity_idempotence_and_non_mutation(
    pool: list[ValidityInterval],
    data: st.DataObject,
) -> None:
    kept = _unique_in_order(data.draw(st.lists(st.sampled_from(pool), min_size=0, max_size=4)))
    folded = data.draw(st.lists(st.sampled_from(pool), min_size=0, max_size=5))
    kept_before = list(kept)
    folded_before = list(folded)

    once = merged_validity(kept, folded)
    twice = merged_validity(once, folded)
    assert once == twice
    assert merged_validity(kept, kept) == kept
    assert kept == kept_before
    assert folded == folded_before


@given(
    kept=st.lists(validity_intervals(), min_size=0, max_size=4),
    folded=st.lists(validity_intervals(), min_size=0, max_size=4),
)
def test_merged_validity_preserves_unique_intervals_in_order(
    kept: list[ValidityInterval],
    folded: list[ValidityInterval],
) -> None:
    kept_unique = _unique_in_order(kept)
    result = merged_validity(kept_unique, folded)
    assert result == _unique_in_order([*kept_unique, *folded])
    for item in kept_unique:
        assert item in result
    for item in folded:
        assert item in result


# --- interval_inconsistency ---


@given(interval=validity_intervals())
def test_interval_inconsistency_none_for_valid_intervals(interval: ValidityInterval) -> None:
    assert interval_inconsistency(interval) is None


@given(
    end_dt=datetimes_utc(),
    non_negative_gap=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 20)),
    basis=st.sampled_from(list(IntervalBasis)),
)
def test_interval_inconsistency_rejects_start_ge_end(
    end_dt: datetime,
    non_negative_gap: timedelta,
    basis: IntervalBasis,
) -> None:
    start_dt = end_dt + non_negative_gap
    bad = ValidityInterval.model_construct(
        start=PreciseInstant(at=start_dt),
        end=PreciseInstant(at=end_dt),
        timeline_id=None,
        witnessed_at=None,
        basis=basis,
    )
    assert interval_inconsistency(bad) is not None
    with pytest.raises(ValidationError):
        ValidityInterval(
            start=PreciseInstant(at=start_dt),
            end=PreciseInstant(at=end_dt),
            basis=basis,
        )


@given(
    start_dt=datetimes_utc(),
    before_delta=st.timedeltas(
        min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 10)
    ),
    span=st.one_of(
        st.none(),
        st.timedeltas(min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 10)),
    ),
    basis=st.sampled_from(list(IntervalBasis)),
)
def test_interval_inconsistency_rejects_witness_before_start(
    start_dt: datetime,
    before_delta: timedelta,
    span: timedelta | None,
    basis: IntervalBasis,
) -> None:
    witness_dt = start_dt - before_delta
    end: ImpreciseInstant = (
        PreciseInstant(at=start_dt + span) if span is not None else UnknownInstant()
    )
    bad = ValidityInterval.model_construct(
        start=PreciseInstant(at=start_dt),
        end=end,
        timeline_id=None,
        witnessed_at=PreciseInstant(at=witness_dt),
        basis=basis,
    )
    assert interval_inconsistency(bad) is not None
    with pytest.raises(ValidationError):
        ValidityInterval(
            start=PreciseInstant(at=start_dt),
            end=end,
            witnessed_at=PreciseInstant(at=witness_dt),
            basis=basis,
        )


@given(
    end_dt=datetimes_utc(),
    after_delta=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365 * 10)),
    span=st.one_of(
        st.none(),
        st.timedeltas(min_value=timedelta(microseconds=1), max_value=timedelta(days=365 * 10)),
    ),
    basis=st.sampled_from(list(IntervalBasis)),
)
def test_interval_inconsistency_rejects_witness_at_or_after_end(
    end_dt: datetime,
    after_delta: timedelta,
    span: timedelta | None,
    basis: IntervalBasis,
) -> None:
    witness_dt = end_dt + after_delta
    start: ImpreciseInstant = (
        PreciseInstant(at=end_dt - span) if span is not None else UnknownInstant()
    )
    bad = ValidityInterval.model_construct(
        start=start,
        end=PreciseInstant(at=end_dt),
        timeline_id=None,
        witnessed_at=PreciseInstant(at=witness_dt),
        basis=basis,
    )
    assert interval_inconsistency(bad) is not None
    with pytest.raises(ValidationError):
        ValidityInterval(
            start=start,
            end=PreciseInstant(at=end_dt),
            witnessed_at=PreciseInstant(at=witness_dt),
            basis=basis,
        )
