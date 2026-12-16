"""Hypothesis property tests for timestamps, node lifecycles, value signals, and agents.

Tests `epimemer.storage.timestamps` and `epimemer.core.types`.
"""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from epimemer.core.types import (
    Agent,
    EpistemicNode,
    Fact,
    Inference,
    LifecycleEpisode,
    NodeStatus,
    Topic,
    ValueSignal,
    absorbed_agent_ids,
    absorbing,
    agent_name,
    is_retired,
    live_agents,
    merged_value_signal,
    reinstated,
    resolve_agent,
    retired,
    retired_agents,
    retired_at,
    serving_agents,
    was_active_at,
    with_retirement,
    with_return,
)
from epimemer.storage.timestamps import iso_micros
from tests.strategies import agents, datetimes_mixed_tz, datetimes_utc, value_signals

_RETIREMENT_STATUSES: tuple[NodeStatus, ...] = tuple(
    status for status in NodeStatus if status is not NodeStatus.ACTIVE
)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@st.composite
def _fixed_offsets(draw: st.DrawFn) -> timezone:
    quarter_hours = draw(st.integers(min_value=-48, max_value=56))
    minutes = 60 if quarter_hours == 0 else quarter_hours * 15
    return timezone(timedelta(minutes=minutes))


@st.composite
def _monotonic_lifecycle_node(
    draw: st.DrawFn,
) -> tuple[EpistemicNode, list[tuple[datetime, datetime | None]]]:
    """Build a node through an arbitrary monotonic `with_retirement` / `with_return` sequence."""
    created_at = draw(datetimes_utc(min_year=1950, max_year=2040))
    n_transitions = draw(st.integers(min_value=0, max_value=6))
    cursor = created_at
    episodes: list[LifecycleEpisode] = []
    spells: list[tuple[datetime, datetime | None]] = []
    currently_retired = False
    last_status = NodeStatus.ACTIVE
    last_retired_at: datetime | None = None

    for _ in range(n_transitions):
        step = draw(
            st.timedeltas(min_value=timedelta(microseconds=1), max_value=timedelta(days=180))
        )
        cursor = cursor + step
        if not currently_retired:
            because = draw(st.sampled_from(_RETIREMENT_STATUSES))
            episodes_before = list(episodes)
            episodes = with_retirement(episodes, at=cursor, because=because)
            assert len(episodes) == len(episodes_before) + 1
            spells.append((cursor, None))
            currently_retired = True
            last_status = because
            last_retired_at = cursor
        else:
            episodes = with_return(episodes, at=cursor)
            start_dt, _ = spells[-1]
            spells[-1] = (start_dt, cursor)
            currently_retired = False
            last_status = NodeStatus.ACTIVE
            last_retired_at = None

    node_kind = draw(st.sampled_from(("topic", "fact", "inference")))
    if node_kind == "topic":
        node: EpistemicNode = Topic(
            content="topic",
            created_at=created_at,
            status=last_status,
            superseded_at=last_retired_at,
            lifecycle=episodes,
        )
    elif node_kind == "fact":
        node = Fact(
            content="fact",
            source_id="seg-1",
            created_at=created_at,
            status=last_status,
            superseded_at=last_retired_at,
            lifecycle=episodes,
        )
    else:
        node = Inference(
            content="inference",
            source_id="seg-1",
            created_at=created_at,
            status=last_status,
            superseded_at=last_retired_at,
            lifecycle=episodes,
        )
    return node, spells


def _oracle_was_active(
    created_at: datetime,
    spells: list[tuple[datetime, datetime | None]],
    moment: datetime,
) -> bool:
    t = _as_utc(moment)
    if t < _as_utc(created_at):
        return False
    for r_start, r_end in spells:
        if _as_utc(r_start) <= t and (r_end is None or t < _as_utc(r_end)):
            return False
    return True


@st.composite
def _agent_registry(draw: st.DrawFn, min_size: int = 1, max_size: int = 6) -> list[Agent]:
    """Generate a registry of Agents with unique IDs and some optional absorptions."""
    n = draw(st.integers(min_value=min_size, max_value=max_size))
    pool: list[Agent] = []
    for i in range(n):
        base = draw(agents())
        pool.append(
            base.model_copy(
                update={
                    "id": f"agent-{i}",
                    "name": f"Agent {i}" if draw(st.booleans()) else "",
                    "former_ids": [f"legacy-{i}-{k}" for k in range(draw(st.integers(0, 2)))],
                }
            )
        )
    # Optionally absorb some agents into earlier agents without creating cycles.
    if n >= 2:
        absorptions = draw(st.integers(min_value=0, max_value=min(3, n - 1)))
        absorbed_indices: set[int] = set()
        for _ in range(absorptions):
            available = [i for i in range(n) if i not in absorbed_indices]
            if len(available) < 2:
                break
            victim_idx = draw(st.sampled_from(available[1:]))
            survivor_idx = draw(st.sampled_from([i for i in available if i < victim_idx]))
            pool[survivor_idx] = absorbing(pool[survivor_idx], pool[victim_idx])
            absorbed_indices.add(victim_idx)
    return pool


# --- iso_micros ---


@given(
    a=datetimes_mixed_tz(min_year=1, max_year=9999),
    b=datetimes_mixed_tz(min_year=1, max_year=9999),
)
def test_iso_micros_order_and_equality_isomorphism(a: datetime, b: datetime) -> None:
    sa, sb = iso_micros(a), iso_micros(b)
    assert sa.endswith("Z") and sb.endswith("Z")
    assert len(sa) == 27 and len(sb) == 27
    assert (_as_utc(a) < _as_utc(b)) == (sa < sb)
    assert (_as_utc(a) == _as_utc(b)) == (sa == sb)


@given(
    dt=datetimes_utc(min_year=1, max_year=9999),
    offset=_fixed_offsets(),
)
def test_iso_micros_timezone_representation_invariance(dt: datetime, offset: timezone) -> None:
    naive = dt.replace(tzinfo=None)
    shifted = dt.astimezone(offset)
    canonical = iso_micros(dt)
    assert iso_micros(naive) == canonical
    assert iso_micros(shifted) == canonical
    assert datetime.fromisoformat(canonical) == dt


@given(
    base=datetimes_utc(min_year=1, max_year=9999),
    micros=st.integers(min_value=1, max_value=999_999),
)
def test_iso_micros_whole_second_sorts_before_fractional_second(
    base: datetime,
    micros: int,
) -> None:
    whole = base.replace(microsecond=0)
    frac = whole.replace(microsecond=micros)
    assert iso_micros(whole) < iso_micros(frac)


# --- was_active_at and lifecycle transitions ---


@given(
    case=_monotonic_lifecycle_node(),
    extra_probe=datetimes_utc(min_year=1940, max_year=2060),
    offset=_fixed_offsets(),
)
def test_was_active_at_matches_piecewise_oracle_and_clock_invariance(
    case: tuple[EpistemicNode, list[tuple[datetime, datetime | None]]],
    extra_probe: datetime,
    offset: timezone,
) -> None:
    node, spells = case
    probes: list[datetime] = [
        node.created_at - timedelta(microseconds=1),
        node.created_at,
        node.created_at + timedelta(microseconds=1),
        extra_probe,
    ]
    for r_start, r_end in spells:
        probes.extend(
            [
                r_start - timedelta(microseconds=1),
                r_start,
                r_start + timedelta(microseconds=1),
            ]
        )
        if r_end is not None:
            probes.extend(
                [
                    r_end - timedelta(microseconds=1),
                    r_end,
                    r_end + timedelta(microseconds=1),
                ]
            )
            probes.append(r_start + (r_end - r_start) // 2)

    # Explicit boundary checks stated by specification.
    assert was_active_at(node, node.created_at - timedelta(microseconds=1)) is False
    assert was_active_at(node, node.created_at) is True
    for r_start, r_end in spells:
        assert was_active_at(node, r_start) is False
        if r_end is not None:
            assert was_active_at(node, r_end) is True

    for probe in probes:
        expected = _oracle_was_active(node.created_at, spells, probe)
        assert was_active_at(node, probe) is expected
        assert was_active_at(node, probe.replace(tzinfo=None)) is expected
        assert was_active_at(node, probe.astimezone(offset)) is expected


@given(
    at1=datetimes_utc(),
    at2=datetimes_utc(),
    because=st.sampled_from(_RETIREMENT_STATUSES),
)
def test_with_retirement_and_with_return_non_mutating_and_noop_when_closed(
    at1: datetime,
    at2: datetime,
    because: NodeStatus,
) -> None:
    empty: list[LifecycleEpisode] = []
    assert with_return(empty, at=at1) == []

    after_retire = with_retirement(empty, at=at1, because=because)
    assert empty == []
    assert len(after_retire) == 1

    closed = with_return(after_retire, at=at2)
    assert after_retire[0].restored_at is None
    assert closed[0].restored_at == at2

    # Calling with_return again when already closed is a no-op.
    assert with_return(closed, at=at2 + timedelta(seconds=10)) == closed


# --- merged_value_signal ---


@given(signal=value_signals())
def test_merged_value_signal_idempotent(signal: ValueSignal) -> None:
    assert merged_value_signal([signal]) == signal
    assert merged_value_signal([signal, signal]) == signal


@given(signals=st.lists(value_signals(), min_size=2, max_size=5), data=st.data())
def test_merged_value_signal_commutative(
    signals: list[ValueSignal],
    data: st.DataObject,
) -> None:
    permuted = data.draw(st.permutations(signals))
    assert merged_value_signal(signals) == merged_value_signal(permuted)


@given(
    base=st.lists(value_signals(), min_size=1, max_size=4),
    extra=value_signals(),
)
def test_merged_value_signal_monotonic(
    base: list[ValueSignal],
    extra: ValueSignal,
) -> None:
    m1 = merged_value_signal(base)
    m2 = merged_value_signal([*base, extra])

    assert m2.importance >= m1.importance
    assert m2.importance >= extra.importance
    if m1.confidence is not None:
        assert m2.confidence is not None and m2.confidence >= m1.confidence
    if extra.confidence is not None:
        assert m2.confidence is not None and m2.confidence >= extra.confidence
    if m1.retrieved_at is not None:
        assert m2.retrieved_at is not None and m2.retrieved_at >= m1.retrieved_at
    if extra.retrieved_at is not None:
        assert m2.retrieved_at is not None and m2.retrieved_at >= extra.retrieved_at
    if m1.importance_judged_at is not None:
        assert (
            m2.importance_judged_at is not None
            and m2.importance_judged_at >= m1.importance_judged_at
        )
    if extra.importance_judged_at is not None:
        assert (
            m2.importance_judged_at is not None
            and m2.importance_judged_at >= extra.importance_judged_at
        )


def test_merged_value_signal_empty_raises() -> None:
    with pytest.raises(ValueError):
        merged_value_signal([])


# --- Agent lifecycle helpers ---


@given(
    agent=agents(),
    t1=datetimes_utc(),
    t2=datetimes_utc(),
)
def test_agent_retired_and_reinstated_idempotence(
    agent: Agent,
    t1: datetime,
    t2: datetime,
) -> None:
    r1 = retired(agent, t1)
    assert is_retired(r1) is True
    assert retired_at(r1) is not None
    # Idempotent: retiring an already retired agent is a no-op.
    assert retired(r1, t2) == r1

    s1 = reinstated(r1, t2)
    assert is_retired(s1) is False
    assert retired_at(s1) is None
    # Idempotent: reinstating a serving agent is a no-op.
    assert reinstated(s1, t2 + timedelta(seconds=1)) == s1


@given(
    agent=agents(),
    ops=st.lists(
        st.tuples(st.sampled_from(("retire", "reinstate")), datetimes_utc()),
        min_size=1,
        max_size=8,
    ),
)
def test_agent_retirement_history_append_only_and_at_most_one_open(
    agent: Agent,
    ops: list[tuple[str, datetime]],
) -> None:
    current = agent
    for op, at in ops:
        prev_len = len(current.retirements)
        current = retired(current, at) if op == "retire" else reinstated(current, at)
        assert len(current.retirements) >= prev_len
        open_episodes = [ep for ep in current.retirements if ep.reinstated_at is None]
        assert len(open_episodes) <= 1
        if open_episodes:
            assert current.retirements[-1].reinstated_at is None
            assert is_retired(current) is True
        else:
            assert is_retired(current) is False


@given(survivor=agents(), victim=agents())
def test_absorbing_merges_aliases_descriptions_and_timestamps(
    survivor: Agent,
    victim: Agent,
) -> None:
    survivor = survivor.model_copy(update={"id": "agent-survivor", "former_ids": ["old-s"]})
    victim = victim.model_copy(update={"id": "agent-victim", "former_ids": ["old-v"]})

    merged = absorbing(survivor, victim)
    assert victim.id in merged.former_ids
    assert "old-v" in merged.former_ids
    assert "old-s" in merged.former_ids
    assert len(merged.former_ids) == len(set(merged.former_ids))

    expected_digests = {d.digest for d in survivor.descriptions} | {
        d.digest for d in victim.descriptions
    }
    actual_digests = [d.digest for d in merged.descriptions]
    assert set(actual_digests) == expected_digests
    assert len(actual_digests) == len(set(actual_digests))
    assert [d.recorded_at for d in merged.descriptions] == sorted(
        d.recorded_at for d in merged.descriptions
    )

    assert merged.authorised_at == min(survivor.authorised_at, victim.authorised_at)
    seen = [t for t in (survivor.first_seen_at, victim.first_seen_at) if t is not None]
    assert merged.first_seen_at == (min(seen) if seen else None)
    last = [t for t in (survivor.last_seen_at, victim.last_seen_at) if t is not None]
    assert merged.last_seen_at == (max(last) if last else None)

    registry = [merged, victim]
    assert victim.id in absorbed_agent_ids(registry)
    assert live_agents(registry) == [merged]
    assert resolve_agent(registry, victim.id) == merged
    assert resolve_agent(registry, "old-v") == merged


@given(registry=_agent_registry())
def test_live_serving_retired_agents_partition(registry: list[Agent]) -> None:
    absorbed = absorbed_agent_ids(registry)
    live = live_agents(registry)
    serving = serving_agents(registry)
    ret = retired_agents(registry)

    live_ids = {a.id for a in live}
    serving_ids = {a.id for a in serving}
    retired_ids = {a.id for a in ret}

    assert live_ids.isdisjoint(absorbed)
    assert serving_ids.isdisjoint(retired_ids)
    assert serving_ids | retired_ids == live_ids
    assert len(serving) + len(ret) == len(live)
    assert all(not is_retired(a) for a in serving)
    assert all(is_retired(a) for a in ret)


@given(registry=_agent_registry())
def test_resolve_agent_never_returns_absorbed_and_resolves_live_handles(
    registry: list[Agent],
) -> None:
    absorbed = absorbed_agent_ids(registry)
    live = live_agents(registry)

    assert resolve_agent(registry, "") is None
    assert resolve_agent(registry, "   \t\n  ") is None

    for agent in live:
        assert resolve_agent(registry, agent.id) == agent
        assert resolve_agent(registry, f"  {agent.id}  ") == agent
        display = agent_name(agent)
        found_by_name = resolve_agent(registry, display.upper())
        assert found_by_name is not None
        assert found_by_name.id not in absorbed
        for fid in agent.former_ids:
            found_by_former = resolve_agent(registry, fid)
            assert found_by_former is not None
            assert found_by_former.id not in absorbed

    for agent in registry:
        if agent.id in absorbed:
            resolved = resolve_agent(registry, agent.id)
            assert resolved is not None
            assert resolved.id not in absorbed


@given(
    handle=st.text(
        alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-",
        min_size=1,
        max_size=12,
    )
)
def test_resolve_agent_precedence_id_over_name_over_former_id(handle: str) -> None:
    by_id = Agent(id=handle, name="sentinel-distinct-name-id")
    by_name = Agent(id="sentinel-other-id-name", name=handle)
    by_former = Agent(
        id="sentinel-other-id-former",
        name="sentinel-distinct-name-former",
        former_ids=[handle],
    )

    # ID wins over name regardless of list order (without another agent absorbing by_id).
    assert resolve_agent([by_name, by_id], handle) == by_id
    # Name wins over former_id regardless of list order.
    assert resolve_agent([by_former, by_name], handle) == by_name
    assert resolve_agent([by_former, by_name], handle.swapcase()) == by_name
    # Former ID resolves when neither ID nor name matches.
    assert resolve_agent([by_former], handle) == by_former
