"""Hypothesis property tests for reflection bookkeeping, ReflectAttempt, and relation verdicts.

Covers:
1. `ReflectAttempt` validation, UTC normalization, JSON `iso_micros` round-trip,
   immutability, and extreme-datetime overflow rejection.
2. `validate_counter` non-negative 64-bit integer bounds.
3. `RuleBasedStateMachine` for multi-graph reflection bookkeeping on
   `InMemoryStorage` against a reference model.
4. `relation_verdicts_for` ordering invariant on `InMemoryStorage` with out-of-order
   whole-second and fractional `decided_at` timestamps.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from pydantic import ValidationError

from epimemer.core.types import RelationVerdict
from epimemer.storage.memory import InMemoryStorage
from epimemer.storage.protocol import MAX_COUNTER, ReflectAttempt, validate_counter
from epimemer.storage.timestamps import iso_micros

_ISO_MICROS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")

_OUTCOMES: tuple[str, ...] = ("completed", "partial", "timed_out")
_GRAPHS: tuple[str, ...] = ("default", "alpha", "beta", "gamma")
_SECTIONS: tuple[str, ...] = (
    "similar_pairs",
    "split_candidates",
    "pending_review",
    "archival_candidates",
    "relation_pairs",
)


def _as_utc(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


@st.composite
def _mixed_datetimes(draw: st.DrawFn) -> datetime:
    """Naive or offset-aware datetimes, with whole-second and fractional microseconds."""
    base = draw(
        st.datetimes(
            min_value=datetime(1970, 1, 1),
            max_value=datetime(2100, 12, 31, 23, 59, 59),
            timezones=st.none(),
        )
    )
    whole_second = draw(st.booleans())
    micros = 0 if whole_second else draw(st.integers(min_value=1, max_value=999_999))
    base = base.replace(microsecond=micros)

    tz_kind = draw(st.sampled_from(("naive", "utc", "offset")))
    if tz_kind == "naive":
        return base
    if tz_kind == "utc":
        return base.replace(tzinfo=UTC)
    offset_minutes = draw(st.integers(min_value=-12 * 60, max_value=14 * 60))
    return base.replace(tzinfo=timezone(timedelta(minutes=offset_minutes)))


@st.composite
def _reflect_attempts(draw: st.DrawFn) -> ReflectAttempt:
    outcome = draw(st.sampled_from(_OUTCOMES))
    at = draw(_mixed_datetimes())
    not_reached = draw(
        st.tuples(
            *(
                st.text(
                    alphabet=st.characters(
                        blacklist_characters="\x00", blacklist_categories=("Cs",)
                    ),
                    max_size=24,
                )
                for _ in range(draw(st.integers(min_value=0, max_value=4)))
            )
        )
    )
    return ReflectAttempt(outcome=outcome, at=at, not_reached=not_reached)


# --- 1. ReflectAttempt properties ---


@given(
    outcome=st.sampled_from(_OUTCOMES),
    at=_mixed_datetimes(),
    not_reached=st.lists(
        st.text(
            alphabet=st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
            max_size=24,
        ),
        max_size=5,
    ).map(tuple),
)
def test_reflect_attempt_utc_normalization_and_json_round_trip(
    outcome: str,
    at: datetime,
    not_reached: tuple[str, ...],
) -> None:
    attempt = ReflectAttempt(outcome=outcome, at=at, not_reached=not_reached)

    expected_utc = _as_utc(at)
    assert attempt.at == expected_utc
    assert attempt.at.tzinfo is UTC
    assert attempt.outcome == outcome
    assert attempt.not_reached == not_reached

    dumped = attempt.model_dump(mode="json")
    assert dumped["at"] == iso_micros(at)
    assert _ISO_MICROS_RE.fullmatch(dumped["at"])
    assert ReflectAttempt.model_validate(dumped) == attempt

    raw_json = attempt.model_dump_json()
    assert ReflectAttempt.model_validate_json(raw_json) == attempt


@given(attempt=_reflect_attempts())
def test_reflect_attempt_is_immutable_and_hashable(attempt: ReflectAttempt) -> None:
    assert hash(attempt) == hash(ReflectAttempt.model_validate(attempt.model_dump(mode="json")))
    with pytest.raises(ValidationError):
        attempt.outcome = "completed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        attempt.at = datetime(2026, 1, 1, tzinfo=UTC)  # type: ignore[misc]
    with pytest.raises(ValidationError):
        attempt.not_reached = ()  # type: ignore[misc]


@given(
    direction=st.sampled_from(("high", "low")),
    offset_hours=st.integers(min_value=1, max_value=23),
)
def test_reflect_attempt_extreme_offset_raises_validation_error(
    direction: str, offset_hours: int
) -> None:
    if direction == "high":
        at = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-offset_hours)))
    else:
        at = datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=offset_hours)))

    with pytest.raises(ValidationError):
        ReflectAttempt(outcome="completed", at=at)


# --- 2. Counter bounds properties ---


@given(value=st.integers(min_value=0, max_value=MAX_COUNTER))
def test_validate_counter_accepts_non_negative_64_bit_integers(value: int) -> None:
    assert validate_counter(value) == value


@given(
    value=st.one_of(
        st.integers(max_value=-1),
        st.integers(min_value=MAX_COUNTER + 1, max_value=MAX_COUNTER + 10**9),
        st.booleans(),
    )
)
def test_validate_counter_rejects_out_of_bounds_and_booleans(value: int) -> None:
    with pytest.raises(ValueError):
        validate_counter(value)


# --- 3. Multi-graph reflection bookkeeping state machine ---


@dataclass
class _GraphBookkeeping:
    counter: int = 0
    reflect_round: int = 0
    last_attempt: ReflectAttempt | None = None


class ReflectBookkeepingMachine(RuleBasedStateMachine):
    """Stateful model check for multi-graph reflection bookkeeping on InMemoryStorage."""

    def __init__(self) -> None:
        super().__init__()
        self._loop = asyncio.new_event_loop()
        self._store = InMemoryStorage()
        self._current = "default"
        self._model: dict[str, _GraphBookkeeping] = {"default": _GraphBookkeeping()}

    def teardown(self) -> None:
        self._loop.close()

    def _run(self, coro):
        return self._loop.run_until_complete(coro)

    @property
    def _active(self) -> _GraphBookkeeping:
        return self._model[self._current]

    @rule(graph=st.sampled_from(_GRAPHS))
    def switch_database(self, graph: str) -> None:
        self._run(self._store.switch_database(graph))
        self._current = graph
        self._model.setdefault(graph, _GraphBookkeeping())
        assert self._store.current_database == graph

    @rule()
    def bump_reflect_counter(self) -> None:
        got = self._run(self._store.bump_reflect_counter())
        self._active.counter += 1
        assert got == self._active.counter

    @rule(count=st.integers(min_value=0, max_value=500))
    def set_reflect_counter(self, count: int) -> None:
        prev_round = self._active.reflect_round
        prev_attempt = self._active.last_attempt
        self._run(self._store.set_reflect_counter(count))
        self._active.counter = count
        assert self._run(self._store.get_reflect_round()) == prev_round
        assert self._run(self._store.get_last_reflect_attempt()) == prev_attempt

    @rule(round_num=st.integers(min_value=0, max_value=500))
    def set_reflect_round(self, round_num: int) -> None:
        prev_counter = self._active.counter
        prev_attempt = self._active.last_attempt
        self._run(self._store.set_reflect_round(round_num))
        self._active.reflect_round = round_num
        assert self._run(self._store.get_reflect_counter()) == prev_counter
        assert self._run(self._store.get_last_reflect_attempt()) == prev_attempt

    @rule(
        outcome=st.sampled_from(_OUTCOMES),
        at=_mixed_datetimes(),
        not_reached=st.lists(st.sampled_from(_SECTIONS), max_size=4, unique=True).map(tuple),
    )
    def set_last_reflect_attempt(
        self, outcome: str, at: datetime, not_reached: tuple[str, ...]
    ) -> None:
        prev_counter = self._active.counter
        prev_round = self._active.reflect_round
        attempt = ReflectAttempt(outcome=outcome, at=at, not_reached=not_reached)
        self._run(self._store.set_last_reflect_attempt(attempt))
        self._active.last_attempt = attempt
        assert self._run(self._store.get_last_reflect_attempt()) == attempt
        assert self._run(self._store.get_reflect_counter()) == prev_counter
        assert self._run(self._store.get_reflect_round()) == prev_round

    @rule()
    def complete_reflect_round(self) -> None:
        expected_cleared = self._active.counter
        expected_round = self._active.reflect_round + (1 if expected_cleared > 0 else 0)

        before = datetime.now(UTC)
        completion = self._run(self._store.complete_reflect_round())
        after = datetime.now(UTC)

        assert completion.stores_cleared == expected_cleared
        assert completion.reflect_round == expected_round

        saved = self._run(self._store.get_last_reflect_attempt())
        assert saved is not None
        assert saved.outcome == "completed"
        assert saved.not_reached == ()
        assert before <= saved.at <= after

        self._active.counter = 0
        self._active.reflect_round = expected_round
        self._active.last_attempt = saved

    @invariant()
    def all_graphs_match_reference_model(self) -> None:
        active_graph = self._current
        for graph, expected in self._model.items():
            self._run(self._store.switch_database(graph))
            assert self._run(self._store.get_reflect_counter()) == expected.counter
            assert self._run(self._store.get_reflect_round()) == expected.reflect_round
            assert self._run(self._store.get_last_reflect_attempt()) == expected.last_attempt
        self._run(self._store.switch_database(active_graph))


ReflectBookkeepingMachine.TestCase.settings = settings(
    max_examples=40,
    stateful_step_count=25,
    deadline=None,
)
TestReflectBookkeepingStateMachine = ReflectBookkeepingMachine.TestCase


# --- 4. relation_verdicts_for ordering invariant ---


@st.composite
def _verdict_sequence(
    draw: st.DrawFn,
) -> tuple[list[RelationVerdict], list[RelationVerdict]]:
    """Generate target-pair verdicts and distractor verdicts with mixed timestamps."""
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    n_target = draw(st.integers(min_value=0, max_value=12))
    n_other = draw(st.integers(min_value=0, max_value=6))

    def draw_ts() -> datetime:
        delta_s = draw(st.integers(min_value=-5, max_value=5))
        whole = draw(st.booleans())
        micros = 0 if whole else draw(st.integers(min_value=1, max_value=999_999))
        dt = base + timedelta(seconds=delta_s, microseconds=micros)
        tz_kind = draw(st.sampled_from(("utc", "offset", "naive")))
        if tz_kind == "utc":
            return dt
        if tz_kind == "naive":
            return dt.replace(tzinfo=None)
        offset = timezone(timedelta(minutes=draw(st.integers(min_value=-360, max_value=360))))
        return dt.astimezone(offset)

    target: list[RelationVerdict] = []
    for idx in range(n_target):
        pair = ["lbl-a", "lbl-b"] if draw(st.booleans()) else ["lbl-b", "lbl-a"]
        target.append(
            RelationVerdict(
                id=f"tv-{idx}",
                label_ids=pair,
                verdict=draw(st.sampled_from(("distinct", "synonymous", "reopened"))),
                because=f"because-{idx}",
                decided_at=draw_ts(),
            )
        )

    distractor_pairs = (
        ["lbl-a", "lbl-c"],
        ["lbl-c", "lbl-d"],
        ["lbl-a"],
        ["lbl-a", "lbl-b", "lbl-c"],
    )
    others: list[RelationVerdict] = [
        RelationVerdict(
            id=f"ov-{idx}",
            label_ids=draw(st.sampled_from(distractor_pairs)),
            verdict=draw(st.sampled_from(("distinct", "synonymous", "reopened"))),
            because=f"other-{idx}",
            decided_at=draw_ts(),
        )
        for idx in range(n_other)
    ]
    return target, others


@given(data=_verdict_sequence())
def test_relation_verdicts_for_orders_by_decided_at_desc_with_tie_break(
    data: tuple[list[RelationVerdict], list[RelationVerdict]],
) -> None:
    target, others = data

    async def exercise() -> tuple[list[RelationVerdict], list[RelationVerdict]]:
        store = InMemoryStorage()
        # Interleave target and distractor verdicts while keeping target's insertion order.
        combined: list[RelationVerdict] = []
        for idx in range(max(len(target), len(others))):
            if idx < len(target):
                combined.append(target[idx])
            if idx < len(others):
                combined.append(others[idx])
        for verdict in combined:
            await store.record_relation_verdict(verdict)

        forward = list(await store.relation_verdicts_for(["lbl-a", "lbl-b"]))
        reversed_query = list(await store.relation_verdicts_for(["lbl-b", "lbl-a"]))
        return forward, reversed_query

    forward, reversed_query = asyncio.run(exercise())

    assert forward == reversed_query
    assert len(forward) == len(target)
    assert {v.id for v in forward} == {v.id for v in target}

    # Expected order: newest UTC instant first; on ties, later-inserted verdict first.
    expected_ids = [
        v.id for v in sorted(reversed(target), key=lambda v: _as_utc(v.decided_at), reverse=True)
    ]
    assert [v.id for v in forward] == expected_ids
    for prev, nxt in zip(forward, forward[1:], strict=False):
        assert _as_utc(prev.decided_at) >= _as_utc(nxt.decided_at)
