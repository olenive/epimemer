"""Property tests for deferral, review difficulty, judge seats, ring buffer, and batch check."""

from collections import deque
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from epimemer.core.seat import (
    JudgeConfirmation,
    Seat,
    carried_confirmation,
    confirmation_seat,
    seat_changes,
    seat_is_complete,
    with_confirmation,
)
from epimemer.core.types import SUPERSESSION_REASONS, DecisionRecord
from epimemer.pipelines.reflection.batch_validation import (
    ID_VALUED,
    REQUIRED_KEYS,
    malformed_entries,
)
from epimemer.pipelines.reflection.deferral import (
    DeferralState,
    deferral_due,
    deferral_wait,
    rounds_waited,
)
from epimemer.pipelines.review.difficulty import (
    DifficultySignal,
    ScoredDecision,
    merge_source_count,
    review_order,
)
from epimemer.storage.protocol import DeferralSettings
from epimemer.visualization.ring import backfill, remember
from tests.strategies import (
    datetimes_utc,
    decision_records,
    judge_confirmations,
    seats,
)

# --- Local strategies ---


@st.composite
def _deferral_settings(draw: st.DrawFn) -> DeferralSettings:
    return DeferralSettings(
        first_wait=draw(st.integers(min_value=1, max_value=50)),
        cap=draw(st.integers(min_value=1, max_value=500)),
    )


@st.composite
def _deferral_states(draw: st.DrawFn) -> DeferralState:
    return DeferralState(
        count=draw(st.integers(min_value=-5, max_value=30)),
        last_round=draw(st.integers(min_value=-10, max_value=500)),
        last_at=draw(datetimes_utc()),
        because=draw(st.text(max_size=30)),
        judged_by=draw(st.one_of(st.none(), st.just("agent-1"))),
    )


@st.composite
def _scored_decisions_unique_ids(draw: st.DrawFn) -> list[ScoredDecision]:
    n = draw(st.integers(min_value=0, max_value=12))
    items: list[ScoredDecision] = []
    for i in range(n):
        record = draw(decision_records()).model_copy(update={"id": f"dec-{i}"})
        signals = draw(
            st.lists(
                st.sampled_from(list(DifficultySignal)),
                min_size=0,
                max_size=len(DifficultySignal),
                unique=True,
            )
        )
        items.append(ScoredDecision(record=record, signals=signals))
    return items


_JSON_LEAF: st.SearchStrategy[Any] = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-1000, max_value=1000),
    st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
    st.text(max_size=20),
)

_JSON_VALUE: st.SearchStrategy[Any] = st.recursive(
    _JSON_LEAF,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.text(max_size=16), children, max_size=5),
    ),
    max_leaves=10,
)


@st.composite
def _arbitrary_reflection_batches(draw: st.DrawFn) -> dict[str, list[Any] | None]:
    """Arbitrary JSON-like values inside known batch keys, including partial valid shapes."""
    known_keys = [*REQUIRED_KEYS.keys(), *ID_VALUED]
    batch: dict[str, list[Any] | None] = {}
    for field in known_keys:
        if not draw(st.booleans()):
            continue
        if draw(st.sampled_from((False, False, True))):
            batch[field] = None
            continue
        if field in REQUIRED_KEYS:
            # Mix completely arbitrary JSON values with dicts carrying required keys set to
            # arbitrary JSON values so deeper validation branches are exercised.
            required = REQUIRED_KEYS[field]
            entry_strat = st.one_of(
                _JSON_VALUE,
                st.fixed_dictionaries({k: _JSON_VALUE for k in required}),
            )
            batch[field] = draw(st.lists(entry_strat, max_size=4))
        else:
            batch[field] = draw(st.lists(_JSON_VALUE, max_size=4))
    return batch


@st.composite
def _valid_reflection_batches(draw: st.DrawFn) -> dict[str, list[Any]]:
    """Well-formed batches covering every known key in `REQUIRED_KEYS` and `ID_VALUED`."""
    non_blank = st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=24
    ).map(lambda s: s.strip() or "reason")
    node_id = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=12)
    dt_or_iso = st.one_of(datetimes_utc(), datetimes_utc().map(lambda d: d.isoformat()))

    return {
        "similarities": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "pair": st.lists(node_id, min_size=2, max_size=2),
                        "verdict": non_blank,
                    }
                ),
                max_size=3,
            )
        ),
        "relation_verdicts": draw(
            st.lists(
                st.fixed_dictionaries({"pair": st.lists(node_id, min_size=2, max_size=2)}),
                max_size=3,
            )
        ),
        "parents": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "children_ids": st.lists(node_id, max_size=3),
                        "content": non_blank,
                    }
                ),
                max_size=3,
            )
        ),
        "splits": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "topic_id": node_id,
                        "subtopics": st.lists(non_blank, max_size=3),
                    }
                ),
                max_size=3,
            )
        ),
        "enrichments": draw(
            st.lists(
                st.fixed_dictionaries({"topic_id": node_id, "description": non_blank}),
                max_size=3,
            )
        ),
        "merges": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "source_ids": st.lists(node_id, max_size=3),
                        "content": non_blank,
                    }
                ),
                max_size=3,
            )
        ),
        "supersessions": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "old_id": node_id,
                        "by_id": node_id,
                        "because": st.sampled_from(list(SUPERSESSION_REASONS)),
                    }
                ),
                max_size=3,
            )
        ),
        "judgments": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "node_id": node_id,
                        "direction": non_blank,
                        "reason": non_blank,
                    }
                ),
                max_size=3,
            )
        ),
        "boundaries": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "node_id": node_id,
                        "source_id": node_id,
                        "endpoint": st.sampled_from(("start", "end")),
                        "at": dt_or_iso,
                    }
                ),
                max_size=3,
            )
        ),
        "boundaries_declined": draw(
            st.lists(
                st.fixed_dictionaries(
                    {
                        "node_id": node_id,
                        "source_id": node_id,
                        "endpoint": st.sampled_from(("start", "end")),
                        "at": dt_or_iso,
                        "reason": non_blank,
                    }
                ),
                max_size=3,
            )
        ),
        "archivals": draw(st.lists(node_id, max_size=3)),
        "descriptions_confirmed": draw(st.lists(node_id, max_size=3)),
        "splits_declined": draw(st.lists(node_id, max_size=3)),
    }


# --- Deferral properties ---


@given(
    st.integers(min_value=-10, max_value=100),
    st.integers(min_value=-10, max_value=100),
    _deferral_settings(),
)
def test_deferral_wait_bounded_and_monotonic(
    c1: int,
    c2: int,
    settings: DeferralSettings,
) -> None:
    """`deferral_wait` lies in `[min(first_wait, cap), cap]` and is monotonic in `count`."""
    low, high = (c1, c2) if c1 <= c2 else (c2, c1)
    w_low = deferral_wait(low, settings)
    w_high = deferral_wait(high, settings)
    floor = min(settings.first_wait, settings.cap)

    assert floor <= w_low <= settings.cap
    assert floor <= w_high <= settings.cap
    assert w_low <= w_high


@given(
    st.one_of(st.none(), _deferral_states()),
    st.integers(min_value=-50, max_value=600),
    _deferral_settings(),
)
def test_deferral_due_and_rounds_waited_invariants(
    state: DeferralState | None,
    current_round: int,
    settings: DeferralSettings,
) -> None:
    """`deferral_due` is True when unstated or behind `last_round`, and `rounds_waited >= 0`."""
    due = deferral_due(state, current_round, settings)
    if state is None:
        assert due is True
        return

    waited = rounds_waited(state, current_round)
    assert waited >= 0

    if current_round < state.last_round:
        assert due is True
        assert waited == 0
    else:
        assert waited == current_round - state.last_round
        assert due is (waited >= deferral_wait(state.count, settings))


# --- Review difficulty properties ---


@given(_scored_decisions_unique_ids(), st.data())
def test_review_order_two_tiers_sorting_and_permutation_invariance(
    scored: list[ScoredDecision],
    data: st.DataObject,
) -> None:
    """`review_order` separates rated before unrated, orders each tier, and ignores input order."""
    ordered = review_order(scored)
    assert len(ordered) == len(scored)

    # Strict two-tier separation: rated before unrated.
    rated_flags = [item.record.certainty is not None for item in ordered]
    if False in rated_flags:
        first_unrated = rated_flags.index(False)
        assert not any(rated_flags[first_unrated:])

    tier_1 = [item for item in ordered if item.record.certainty is not None]
    tier_2 = [item for item in ordered if item.record.certainty is None]

    # Tier 1: ascending certainty.
    for a, b in zip(tier_1, tier_1[1:], strict=False):
        assert a.record.certainty is not None and b.record.certainty is not None
        assert a.record.certainty <= b.record.certainty

    # Tier 2: descending signal count.
    for a, b in zip(tier_2, tier_2[1:], strict=False):
        assert len(a.signals) >= len(b.signals)

    # Permutation invariance.
    shuffled = data.draw(st.permutations(scored))
    assert review_order(shuffled) == ordered


@given(decision_records())
def test_merge_source_count_non_negative(record: DecisionRecord) -> None:
    """`merge_source_count` is always non-negative."""
    count = merge_source_count(record)
    assert count >= 0
    assert count == max(len(record.subject_ids) - 1, 0)


# --- Judge seat properties ---


@given(
    st.lists(judge_confirmations(), min_size=0, max_size=15),
    st.integers(min_value=0, max_value=10),
)
def test_with_confirmation_capacity_uniqueness_and_ordering(
    stream: list[JudgeConfirmation],
    keep: int,
) -> None:
    """Folding confirmations bounds length by `keep`, deduplicates `(agent_id, seat)`, and sorts."""
    state: list[JudgeConfirmation] = []
    for item in stream:
        state = with_confirmation(state, item, keep=keep)
        assert len(state) <= keep
        keys = [(c.agent_id, confirmation_seat(c).model_dump()) for c in state]
        # Every (agent_id, seat) pair appears at most once.
        seen: list[tuple[str, dict[str, str | None]]] = []
        for key in keys:
            assert key not in seen
            seen.append(key)
        timestamps = [c.confirmed_at for c in state]
        assert timestamps == sorted(timestamps)


@given(
    st.lists(judge_confirmations(), max_size=8),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=1, max_size=12),
    seats(),
)
def test_carried_confirmation_none_for_incomplete_seats(
    confirmations: list[JudgeConfirmation],
    agent_id: str,
    seat: Seat,
) -> None:
    """Incomplete seats never carry a confirmation."""
    result = carried_confirmation(confirmations, agent_id, seat)
    if not seat_is_complete(seat):
        assert result is None
    elif result is not None:
        assert result.agent_id == agent_id
        assert confirmation_seat(result) == seat


@given(seats(), seats())
def test_seat_changes_reflexive_and_symmetric_length(a: Seat, b: Seat) -> None:
    """`seat_changes` is empty for identical seats and symmetric in length."""
    assert seat_changes(a, a) == []
    assert seat_changes(b, b) == []
    assert len(seat_changes(a, b)) == len(seat_changes(b, a))
    assert (len(seat_changes(a, b)) == 0) == (a == b)


# --- Visualization ring buffer properties ---


@given(
    st.lists(st.integers(min_value=-1000, max_value=1000), max_size=40),
    st.integers(min_value=0, max_value=15),
)
def test_ring_matches_bounded_deque_and_does_not_mutate_input(
    items: list[int],
    capacity: int,
) -> None:
    """`remember` and `backfill` match `deque(maxlen=capacity)` without mutating inputs."""
    ring: tuple[int, ...] = ()
    reference: deque[int] = deque(maxlen=capacity)

    for item in items:
        snapshot = ring
        next_ring = remember(ring, item, capacity=capacity)
        reference.append(item)

        assert ring == snapshot
        assert isinstance(next_ring, tuple)
        replayed = backfill(next_ring)
        assert replayed == list(reference)
        # Mutating the backfilled list must not affect the stored ring.
        replayed.append(999_999)
        assert backfill(next_ring) == list(reference)
        ring = next_ring


@given(st.integers(min_value=-1000, max_value=-1))
def test_ring_negative_capacity_raises_value_error(capacity: int) -> None:
    """Negative capacity always raises `ValueError`."""
    with pytest.raises(ValueError):
        remember((), "item", capacity=capacity)


# --- Reflection batch validation properties ---


@given(_arbitrary_reflection_batches())
def test_malformed_entries_never_raises_on_arbitrary_json(
    batch: dict[str, list[Any] | None],
) -> None:
    """`malformed_entries` handles arbitrary JSON-like entries without raising."""
    result = malformed_entries(batch)
    assert isinstance(result, list)
    for entry in result:
        assert isinstance(entry.field, str)
        assert entry.index >= 0
        assert isinstance(entry.problem, str) and entry.problem != ""


@given(_valid_reflection_batches())
def test_malformed_entries_accepts_well_formed_batches(
    batch: dict[str, list[Any]],
) -> None:
    """Well-formed entries across all known batch keys produce no malformed findings."""
    assert malformed_entries(batch) == []
