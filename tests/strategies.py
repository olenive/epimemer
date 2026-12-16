"""Shared, composable Hypothesis strategies for the Epimemer domain.

Every strategy builds valid Pydantic models constructively so Hypothesis spends
its budget exploring edge cases and shrinking counterexamples rather than
discarding rejected draws.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone
from itertools import islice
from typing import Any

from dateutil.rrule import rrulestr
from hypothesis import strategies as st

from epimemer.core.seat import JudgeConfirmation, Seat
from epimemer.core.temporal import (
    ImpreciseInstant,
    IntervalBasis,
    NamedInstant,
    PreciseInstant,
    UnboundedInstant,
    UnknownInstant,
    ValidityInterval,
)
from epimemer.core.types import (
    PROVENANCE_EDGE_TYPES,
    Agent,
    AgentDescription,
    BoundChange,
    CalendarRule,
    ClaimKind,
    ConstraintRetirement,
    DecisionKind,
    DecisionRecord,
    EdgeType,
    EpistemicNode,
    Fact,
    Inference,
    JudgeRef,
    LifecycleEpisode,
    Metacontext,
    NodeEdge,
    NodeStatus,
    OrderingConstraint,
    PeriodicRule,
    RawDocument,
    Recurrence,
    RecurrenceBounds,
    RecurrenceException,
    RelationLabel,
    RelationVerdict,
    RetirementEpisode,
    Segment,
    Timeline,
    Timepoint,
    Topic,
    ValueSignal,
    description_digest,
    relation_pair_key,
)

__all__ = [
    "agents",
    "calendar_rules",
    "datetimes_mixed_tz",
    "datetimes_utc",
    "decision_records",
    "epistemic_nodes",
    "facts",
    "imprecise_instants",
    "inferences",
    "judge_confirmations",
    "judge_refs",
    "lifecycle_episodes",
    "metacontexts",
    "metadata_dicts",
    "node_edges",
    "ordering_constraints",
    "periodic_rules",
    "raw_documents",
    "recurrences",
    "relation_labels",
    "relation_verdicts",
    "seats",
    "segments",
    "small_directed_graphs",
    "timelines",
    "timepoints",
    "topics",
    "unicode_texts",
    "validity_intervals",
    "value_signals",
]

# --- Character sets and small building blocks ---

# Exclude NUL bytes and UTF-16 surrogates so generated strings remain valid
# UTF-8 across JSON, SQLite, SurrealDB, and Postgres backends.
_SAFE_CHARS = st.characters(
    blacklist_characters="\x00",
    blacklist_categories=("Cs",),
)

_HEX_ALPHABET = "0123456789abcdef"
_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_KEY_FIRST = "abcdefghijklmnopqrstuvwxyz"
_KEY_REST = "abcdefghijklmnopqrstuvwxyz0123456789_"

_RETIREMENT_STATUSES: tuple[NodeStatus, ...] = tuple(
    status for status in NodeStatus if status is not NodeStatus.ACTIVE
)

_WEEKDAYS: tuple[str, ...] = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_MONTHLY_ORDINALS: tuple[int, ...] = (1, 2, 3, 4, -1)

_ASCII_WORDS: tuple[str, ...] = (
    "alpha",
    "beta",
    "graph",
    "memory",
    "claim",
    "timeline",
    "period",
    "source",
    "review",
    "verdict",
    "context",
    "signal",
    "history",
    "archive",
    "witness",
)

_COMBINING_AND_ACCENTED: tuple[str, ...] = (
    "café",
    "cafe\u0301",
    "naïve",
    "nai\u0308ve",
    "résumé",
    "über",
    "Ångström",
    "coöperate",
    "São",
    "façade",
)

_NON_ASCII_WORDS: tuple[str, ...] = (
    "Ленинград",
    "Москва",
    "東京",
    "記憶",
    "άλφα",
    "Ωμέγα",
    "مرحبا",
    "שלום",
    "テスト",
    "서울",
)

_PUNCTUATION: tuple[str, ...] = (
    ".",
    ",",
    ";",
    ":",
    "!",
    "?",
    "-",
    "/",
    "(",
    ")",
    "'",
    '"',
    "...",
)

_WHITESPACE_SEPARATORS: tuple[str, ...] = (" ", " ", " ", "\n", "\t", "  ")

_TICKET_PREFIXES: tuple[str, ...] = ("JIRA", "PR", "RFC", "BUG", "EP", "T")

_SAFE_UNIT_FLOATS = st.floats(
    min_value=0.0,
    max_value=1.0,
    allow_nan=False,
    allow_infinity=False,
    allow_subnormal=False,
)

_SAFE_METADATA_FLOATS = st.floats(
    min_value=-1e9,
    max_value=1e9,
    allow_nan=False,
    allow_infinity=False,
    allow_subnormal=False,
)


def _identifiers(prefix: str = "id") -> st.SearchStrategy[str]:
    return st.text(alphabet=_ID_ALPHABET, min_size=1, max_size=10).map(
        lambda suffix: f"{prefix}-{suffix}"
    )


def _short_labels() -> st.SearchStrategy[str]:
    return st.one_of(
        st.sampled_from(
            (
                "during the Renaissance",
                "before the treaty",
                "Q3 release",
                "early 1990s",
                "founding day",
                "café opening",
                "JIRA-4417",
            )
        ),
        st.text(alphabet=_ID_ALPHABET + " -", min_size=1, max_size=24).map(
            lambda s: s.strip() or "label"
        ),
    )


@st.composite
def _ticket_ids(draw: st.DrawFn) -> str:
    prefix = draw(st.sampled_from(_TICKET_PREFIXES))
    sep = draw(st.sampled_from(("-", "_", "#")))
    number = draw(st.integers(min_value=1, max_value=99999))
    return f"{prefix}{sep}{number}"


# --- Text and metadata ---


@st.composite
def unicode_texts(
    draw: st.DrawFn,
    min_tokens: int = 0,
    max_tokens: int = 12,
) -> str:
    """Rich text mixing ASCII words, punctuation, combining marks, ticket IDs, and scripts."""
    token_strategy = st.one_of(
        st.sampled_from(_ASCII_WORDS),
        st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=1, max_size=12
        ),
        st.sampled_from(_COMBINING_AND_ACCENTED),
        st.sampled_from(_NON_ASCII_WORDS),
        _ticket_ids(),
        st.sampled_from(_PUNCTUATION),
        st.text(alphabet=_SAFE_CHARS, min_size=1, max_size=10).map(lambda s: s.strip() or "x"),
    )
    tokens = draw(st.lists(token_strategy, min_size=min_tokens, max_size=max_tokens))
    if not tokens:
        return ""
    parts = [tokens[0]]
    for token in tokens[1:]:
        parts.append(draw(st.sampled_from(_WHITESPACE_SEPARATORS)))
        parts.append(token)
    return "".join(parts)


@st.composite
def _metadata_keys(draw: st.DrawFn) -> str:
    head = draw(st.sampled_from(_KEY_FIRST))
    tail = draw(st.text(alphabet=_KEY_REST, min_size=0, max_size=7))
    return head + tail


def metadata_dicts(
    max_size: int = 5,
    max_leaves: int = 10,
) -> st.SearchStrategy[dict[str, Any]]:
    """Nested JSON-safe metadata dicts with None values, lists with None, and finite floats."""
    keys = _metadata_keys()
    leaves: st.SearchStrategy[Any] = st.one_of(
        st.none(),
        st.none(),
        st.booleans(),
        st.integers(min_value=-1_000_000, max_value=1_000_000),
        _SAFE_METADATA_FLOATS,
        st.text(alphabet=_SAFE_CHARS, min_size=0, max_size=24),
    )
    values = st.recursive(
        leaves,
        lambda children: st.one_of(
            st.lists(children, max_size=4),
            st.dictionaries(keys, children, max_size=4),
        ),
        max_leaves=max_leaves,
    )
    return st.dictionaries(keys, values, max_size=max_size)


# --- Datetimes ---


def _datetime_bounds(min_year: int, max_year: int) -> tuple[datetime, datetime]:
    # Leave a one-day margin at the extreme ends of Python's datetime range so
    # fixed-offset conversions to UTC never overflow.
    min_dt = datetime(min_year, 1, 2) if min_year == 1 else datetime(min_year, 1, 1)
    max_dt = (
        datetime(max_year, 12, 30, 23, 59, 59, 999_999)
        if max_year == 9999
        else datetime(max_year, 12, 31, 23, 59, 59, 999_999)
    )
    return min_dt, max_dt


@st.composite
def _non_utc_timezones(draw: st.DrawFn) -> timezone:
    quarter_hours = draw(st.integers(min_value=-48, max_value=56))
    minutes = 60 if quarter_hours == 0 else quarter_hours * 15
    return timezone(timedelta(minutes=minutes))


@st.composite
def datetimes_utc(
    draw: st.DrawFn,
    min_year: int = 1900,
    max_year: int = 2100,
) -> datetime:
    """UTC-aware datetimes hitting whole seconds frequently alongside microseconds."""
    min_dt, max_dt = _datetime_bounds(min_year, max_year)
    dt = draw(st.datetimes(min_value=min_dt, max_value=max_dt))
    if not draw(st.booleans()):
        dt = dt.replace(microsecond=0)
    return dt.replace(tzinfo=UTC)


@st.composite
def datetimes_mixed_tz(
    draw: st.DrawFn,
    min_year: int = 1900,
    max_year: int = 2100,
) -> datetime:
    """Datetimes spanning naive, UTC, and fixed non-UTC offsets, with frequent whole seconds."""
    min_dt, max_dt = _datetime_bounds(min_year, max_year)
    dt = draw(st.datetimes(min_value=min_dt, max_value=max_dt))
    if not draw(st.booleans()):
        dt = dt.replace(microsecond=0)
    tz_kind = draw(st.sampled_from(("naive", "utc", "offset")))
    if tz_kind == "naive":
        return dt
    if tz_kind == "utc":
        return dt.replace(tzinfo=UTC)
    return dt.replace(tzinfo=draw(_non_utc_timezones()))


# --- Valid-time instants and intervals ---


@st.composite
def imprecise_instants(
    draw: st.DrawFn,
    allow_unbounded: bool = True,
) -> ImpreciseInstant:
    """Any ImpreciseInstant variant: precise, named, unknown, or unbounded."""
    kinds = ["precise", "named", "unknown"]
    if allow_unbounded:
        kinds.append("unbounded")
    kind = draw(st.sampled_from(kinds))
    if kind == "precise":
        return PreciseInstant(
            at=draw(datetimes_utc()),
            label=draw(st.one_of(st.none(), _short_labels())),
        )
    if kind == "named":
        return NamedInstant(label=draw(_short_labels()))
    if kind == "unknown":
        return UnknownInstant()
    return UnboundedInstant()


def _draw_timeline_id(
    draw: st.DrawFn,
    timeline_ids: Sequence[str | None] | st.SearchStrategy[str | None] | str | None,
) -> str | None:
    if timeline_ids is None:
        return draw(st.one_of(st.none(), st.sampled_from(("tl-a", "tl-b"))))
    if isinstance(timeline_ids, st.SearchStrategy):
        return draw(timeline_ids)
    if isinstance(timeline_ids, str):
        return timeline_ids
    return draw(st.sampled_from(list(timeline_ids)))


@st.composite
def validity_intervals(
    draw: st.DrawFn,
    timeline_ids: Sequence[str | None] | st.SearchStrategy[str | None] | str | None = None,
) -> ValidityInterval:
    """Always-valid ValidityInterval respecting start < end and witness in [start, end)."""
    endpoint_kinds = ("precise", "named", "unknown", "unbounded")
    start_kind = draw(st.sampled_from(endpoint_kinds))
    end_kind = draw(st.sampled_from(endpoint_kinds))

    start_dt: datetime | None = None
    end_dt: datetime | None = None

    if start_kind == "precise" and end_kind == "precise":
        start_dt = draw(datetimes_utc())
        span = draw(
            st.timedeltas(
                min_value=timedelta(microseconds=1),
                max_value=timedelta(days=365 * 50),
            )
        )
        end_dt = start_dt + span
        start: ImpreciseInstant = PreciseInstant(
            at=start_dt,
            label=draw(st.one_of(st.none(), _short_labels())),
        )
        end: ImpreciseInstant = PreciseInstant(
            at=end_dt,
            label=draw(st.one_of(st.none(), _short_labels())),
        )
    else:
        if start_kind == "precise":
            start_dt = draw(datetimes_utc())
            start = PreciseInstant(
                at=start_dt,
                label=draw(st.one_of(st.none(), _short_labels())),
            )
        elif start_kind == "named":
            start = NamedInstant(label=draw(_short_labels()))
        elif start_kind == "unknown":
            start = UnknownInstant()
        else:
            start = UnboundedInstant()

        if end_kind == "precise":
            end_dt = draw(datetimes_utc())
            end = PreciseInstant(
                at=end_dt,
                label=draw(st.one_of(st.none(), _short_labels())),
            )
        elif end_kind == "named":
            end = NamedInstant(label=draw(_short_labels()))
        elif end_kind == "unknown":
            end = UnknownInstant()
        else:
            end = UnboundedInstant()

    witness_choice = draw(st.sampled_from(("none", "precise", "named", "unknown", "unbounded")))
    witnessed_at: ImpreciseInstant | None
    if witness_choice == "none":
        witnessed_at = None
    elif witness_choice == "named":
        witnessed_at = NamedInstant(label=draw(_short_labels()))
    elif witness_choice == "unknown":
        witnessed_at = UnknownInstant()
    elif witness_choice == "unbounded":
        witnessed_at = UnboundedInstant()
    else:
        if start_dt is not None and end_dt is not None:
            span_us = (end_dt - start_dt) // timedelta(microseconds=1)
            offset_us = draw(st.integers(min_value=0, max_value=span_us - 1))
            witness_dt = start_dt + timedelta(microseconds=offset_us)
        elif start_dt is not None:
            offset = draw(
                st.timedeltas(
                    min_value=timedelta(0),
                    max_value=timedelta(days=365 * 50),
                )
            )
            witness_dt = start_dt + offset
        elif end_dt is not None:
            offset = draw(
                st.timedeltas(
                    min_value=timedelta(microseconds=1),
                    max_value=timedelta(days=365 * 50),
                )
            )
            witness_dt = end_dt - offset
        else:
            witness_dt = draw(datetimes_utc())
        witnessed_at = PreciseInstant(
            at=witness_dt,
            label=draw(st.one_of(st.none(), _short_labels())),
        )

    return ValidityInterval(
        start=start,
        end=end,
        timeline_id=_draw_timeline_id(draw, timeline_ids),
        witnessed_at=witnessed_at,
        basis=draw(st.sampled_from(list(IntervalBasis))),
    )


# --- Judge refs, value signals, and lifecycle episodes ---


@st.composite
def judge_refs(draw: st.DrawFn) -> JudgeRef:
    """A JudgeRef with a short agent ID and a 16-hex-character description digest."""
    return JudgeRef(
        agent_id=draw(_identifiers("agent")),
        digest=draw(st.text(alphabet=_HEX_ALPHABET, min_size=16, max_size=16)),
    )


@st.composite
def value_signals(draw: st.DrawFn) -> ValueSignal:
    """A ValueSignal with bounded confidence and importance and consistent judgment attribution."""
    judged_at = draw(st.one_of(st.none(), datetimes_utc()))
    judged_by = draw(st.one_of(st.none(), judge_refs())) if judged_at is not None else None
    return ValueSignal(
        confidence=draw(st.one_of(st.none(), _SAFE_UNIT_FLOATS)),
        importance=draw(_SAFE_UNIT_FLOATS),
        retrieved_at=draw(st.one_of(st.none(), datetimes_utc())),
        importance_judged_at=judged_at,
        importance_judged_by=judged_by,
    )


@st.composite
def lifecycle_episodes(draw: st.DrawFn) -> LifecycleEpisode:
    """A single LifecycleEpisode with a retirement status and optional return after retirement."""
    because = draw(st.sampled_from(_RETIREMENT_STATUSES))
    retired_at = draw(datetimes_utc())
    is_restored = draw(st.booleans())
    restored_at: datetime | None = None
    restored_by: JudgeRef | None = None
    if is_restored:
        restored_at = retired_at + draw(
            st.timedeltas(
                min_value=timedelta(microseconds=1),
                max_value=timedelta(days=365 * 5),
            )
        )
        restored_by = draw(st.one_of(st.none(), judge_refs()))
    counterpart = (
        None if because is NodeStatus.ARCHIVED else draw(st.one_of(st.none(), _identifiers("node")))
    )
    return LifecycleEpisode(
        retired_at=retired_at,
        because=because,
        counterpart=counterpart,
        restored_at=restored_at,
        retired_by=draw(st.one_of(st.none(), judge_refs())),
        restored_by=restored_by,
    )


def _draw_node_lifecycle(
    draw: st.DrawFn,
    created_at: datetime,
) -> tuple[NodeStatus, datetime | None, list[LifecycleEpisode]]:
    """Build a consistent (status, superseded_at, lifecycle) triple starting from created_at."""
    status = draw(st.sampled_from(list(NodeStatus)))
    n_closed = draw(st.integers(min_value=0, max_value=2))
    episodes: list[LifecycleEpisode] = []
    cursor = created_at
    for _ in range(n_closed):
        retired_at = cursor + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=365))
        )
        restored_at = retired_at + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=365))
        )
        because = draw(st.sampled_from(_RETIREMENT_STATUSES))
        episodes.append(
            LifecycleEpisode(
                retired_at=retired_at,
                because=because,
                counterpart=None if because is NodeStatus.ARCHIVED else draw(_identifiers("node")),
                restored_at=restored_at,
                retired_by=draw(st.one_of(st.none(), judge_refs())),
                restored_by=draw(st.one_of(st.none(), judge_refs())),
            )
        )
        cursor = restored_at

    if status is NodeStatus.ACTIVE:
        return status, None, episodes

    retired_at = cursor + draw(
        st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=365))
    )
    if draw(st.booleans()):
        episodes.append(
            LifecycleEpisode(
                retired_at=retired_at,
                because=status,
                counterpart=None if status is NodeStatus.ARCHIVED else draw(_identifiers("node")),
                restored_at=None,
                retired_by=draw(st.one_of(st.none(), judge_refs())),
                restored_by=None,
            )
        )
    return status, retired_at, episodes


# --- Timelines and recurrences ---


@st.composite
def timepoints(
    draw: st.DrawFn,
    allow_vague: bool = True,
    allow_intervals: bool = True,
) -> Timepoint:
    """Valid Timepoint: instant, interval (with start < end), or vague (non-blank label)."""
    kinds = ["instant"]
    if allow_intervals:
        kinds.append("interval")
    if allow_vague:
        kinds.append("vague")
    kind = draw(st.sampled_from(kinds))

    if kind == "vague":
        start = None
        end = None
        label: str | None = draw(_short_labels())
    elif kind == "instant":
        start = draw(datetimes_utc())
        end = None
        label = draw(st.one_of(st.none(), _short_labels()))
    else:
        start = draw(datetimes_utc())
        end = start + draw(
            st.timedeltas(
                min_value=timedelta(microseconds=1),
                max_value=timedelta(days=365 * 20),
            )
        )
        label = draw(st.one_of(st.none(), _short_labels()))

    return Timepoint(
        id=draw(_identifiers("tp")),
        start=start,
        end=end,
        label=label,
        metadata=draw(metadata_dicts(max_size=3, max_leaves=6)),
    )


@st.composite
def ordering_constraints(
    draw: st.DrawFn,
    point_ids: Sequence[str] | None = None,
) -> OrderingConstraint:
    """An OrderingConstraint between two distinct timepoint IDs."""
    if point_ids is not None and len(point_ids) >= 2:
        earlier_id, later_id = draw(
            st.lists(st.sampled_from(list(point_ids)), min_size=2, max_size=2, unique=True)
        )
    else:
        earlier_id = draw(_identifiers("tp"))
        later_id = draw(_identifiers("tp"))
        if earlier_id == later_id:
            later_id = f"{later_id}-b"

    asserted_at = draw(datetimes_utc())
    retired: ConstraintRetirement | None = None
    if draw(st.booleans()):
        retired = ConstraintRetirement(
            because=draw(_short_labels()),
            judged_by=draw(st.one_of(st.none(), judge_refs())),
            at=asserted_at
            + draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365))),
            contradiction_id=draw(st.one_of(st.none(), _identifiers("contra"))),
            superseded_by=draw(st.one_of(st.none(), _identifiers("oc"))),
        )

    return OrderingConstraint(
        id=draw(_identifiers("oc")),
        earlier_id=earlier_id,
        later_id=later_id,
        source_id=draw(_identifiers("doc")),
        basis=draw(st.sampled_from(list(IntervalBasis))),
        because=draw(st.one_of(st.none(), _short_labels())),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        asserted_at=asserted_at,
        retired=retired,
    )


@st.composite
def periodic_rules(draw: st.DrawFn) -> PeriodicRule:
    """A PeriodicRule with a UTC anchor and positive period."""
    anchor = draw(datetimes_utc(min_year=1980, max_year=2040))
    period = draw(
        st.one_of(
            st.sampled_from(
                (
                    timedelta(minutes=15),
                    timedelta(hours=1),
                    timedelta(hours=6),
                    timedelta(days=1),
                    timedelta(days=7),
                    timedelta(days=14),
                    timedelta(days=30),
                )
            ),
            st.timedeltas(min_value=timedelta(minutes=1), max_value=timedelta(days=365)),
        )
    )
    return PeriodicRule(anchor=anchor, period=period)


@st.composite
def calendar_rules(draw: st.DrawFn) -> CalendarRule:
    """Valid RFC 5545 CalendarRule with DTSTART and DAILY, WEEKLY, or MONTHLY frequency."""
    dtstart = draw(datetimes_utc(min_year=1990, max_year=2035)).replace(microsecond=0)
    dtstart_str = dtstart.strftime("%Y%m%dT%H%M%SZ")

    freq = draw(st.sampled_from(("DAILY", "WEEKLY", "MONTHLY")))
    interval = draw(st.integers(min_value=1, max_value=4))
    parts = [f"FREQ={freq}"]
    if interval > 1:
        parts.append(f"INTERVAL={interval}")

    if freq == "WEEKLY" and draw(st.booleans()):
        days = draw(st.lists(st.sampled_from(_WEEKDAYS), min_size=1, max_size=3, unique=True))
        parts.append("BYDAY=" + ",".join(days))
    elif freq == "MONTHLY":
        month_mode = draw(st.sampled_from(("none", "bymonthday", "byday")))
        if month_mode == "bymonthday":
            day_num = draw(st.integers(min_value=1, max_value=28))
            parts.append(f"BYMONTHDAY={day_num}")
        elif month_mode == "byday":
            ordinal = draw(st.sampled_from(_MONTHLY_ORDINALS))
            weekday = draw(st.sampled_from(_WEEKDAYS))
            parts.append(f"BYDAY={ordinal}{weekday}")

    limit_mode = draw(st.sampled_from(("unbounded", "count", "until")))
    if limit_mode == "count":
        count = draw(st.integers(min_value=6, max_value=40))
        parts.append(f"COUNT={count}")
    elif limit_mode == "until":
        # Five years out guarantees at least 12 occurrences even for INTERVAL=4 MONTHLY.
        until_dt = dtstart + timedelta(days=365 * 5)
        parts.append("UNTIL=" + until_dt.strftime("%Y%m%dT%H%M%SZ"))

    rrule_text = f"DTSTART:{dtstart_str}\nRRULE:{';'.join(parts)}"
    return CalendarRule(rrule=rrule_text)


def _sample_rule_grid(rule: PeriodicRule | CalendarRule, count: int = 12) -> list[datetime]:
    if isinstance(rule, PeriodicRule):
        return [rule.anchor + i * rule.period for i in range(count)]
    return [
        dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        for dt in islice(rrulestr(rule.rrule), count)
    ]


@st.composite
def recurrences(
    draw: st.DrawFn,
    allow_exceptions: bool = True,
) -> Recurrence:
    """A Recurrence whose bounds are ordered and whose exceptions sit on actual grid points."""
    rule: PeriodicRule | CalendarRule = draw(st.one_of(periodic_rules(), calendar_rules()))
    grid = _sample_rule_grid(rule, count=12)

    start_idx = 0
    bounds_start: datetime | None = None
    if grid and draw(st.booleans()):
        start_idx = draw(st.integers(min_value=0, max_value=min(2, len(grid) - 1)))
        bounds_start = grid[start_idx]

    bounds_end: datetime | None = None
    if grid and draw(st.booleans()):
        end_idx = draw(st.integers(min_value=start_idx, max_value=len(grid) - 1))
        bounds_end = grid[end_idx]

    bound_changes: list[BoundChange] = []
    n_changes = draw(st.integers(min_value=0, max_value=2))
    for _ in range(n_changes):
        ends_at: datetime | None = None
        if grid and draw(st.booleans()):
            bc_idx = draw(st.integers(min_value=start_idx, max_value=len(grid) - 1))
            ends_at = grid[bc_idx]
        bound_changes.append(
            BoundChange(
                ends_at=ends_at,
                because=draw(_short_labels()),
                judged_by=draw(st.one_of(st.none(), judge_refs())),
                at=draw(datetimes_utc()),
            )
        )

    effective_end = bound_changes[-1].ends_at if bound_changes else bounds_end
    active_grid = [
        moment
        for moment in grid
        if (bounds_start is None or moment >= bounds_start)
        and (effective_end is None or moment <= effective_end)
    ]

    exceptions: list[RecurrenceException] = []
    if allow_exceptions and active_grid:
        chosen = draw(
            st.lists(
                st.sampled_from(active_grid),
                min_size=0,
                max_size=min(3, len(active_grid)),
                unique=True,
            )
        )
        for occ_start in chosen:
            exc_kind = draw(st.sampled_from(("cancelled", "moved")))
            moved_to: datetime | None = None
            if exc_kind == "moved":
                shift = draw(
                    st.one_of(
                        st.timedeltas(
                            min_value=-timedelta(days=7),
                            max_value=-timedelta(minutes=1),
                        ),
                        st.timedeltas(
                            min_value=timedelta(minutes=1),
                            max_value=timedelta(days=7),
                        ),
                    )
                )
                moved_to = occ_start + shift
            exceptions.append(
                RecurrenceException(
                    occurrence_start=occ_start,
                    kind=exc_kind,
                    moved_to=moved_to,
                    source_id=draw(st.one_of(st.none(), _identifiers("doc"))),
                    because=draw(st.one_of(st.none(), _short_labels())),
                    judged_by=draw(st.one_of(st.none(), judge_refs())),
                    at=draw(datetimes_utc()),
                )
            )

    duration = draw(
        st.one_of(
            st.just(timedelta(0)),
            st.timedeltas(min_value=timedelta(minutes=5), max_value=timedelta(days=2)),
        )
    )
    return Recurrence(
        id=draw(_identifiers("rec")),
        label=draw(_short_labels()),
        rule=rule,
        duration=duration,
        bounds=RecurrenceBounds(start=bounds_start, end=bounds_end),
        bound_changes=bound_changes,
        exceptions=exceptions,
        source_id=draw(st.one_of(st.none(), _identifiers("doc"))),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        asserted_at=draw(datetimes_utc()),
    )


@st.composite
def timelines(
    draw: st.DrawFn,
    max_points: int = 8,
    allow_vague: bool = True,
    allow_intervals: bool = True,
    max_recurrences: int = 0,
) -> Timeline:
    """A Timeline with unique timepoint IDs, sorted concrete points before vague points."""
    n_points = draw(st.integers(min_value=0, max_value=max_points))
    raw_points = [
        draw(timepoints(allow_vague=allow_vague, allow_intervals=allow_intervals)).model_copy(
            update={"id": f"tp-{i}"}
        )
        for i in range(n_points)
    ]
    concrete = sorted((tp for tp in raw_points if tp.start is not None), key=lambda tp: tp.start)
    vague = [tp for tp in raw_points if tp.start is None]

    n_recs = draw(st.integers(min_value=0, max_value=max_recurrences))
    recs = [draw(recurrences()).model_copy(update={"id": f"rec-{i}"}) for i in range(n_recs)]

    return Timeline(
        id=draw(_identifiers("tl")),
        name=draw(_short_labels()),
        description=draw(st.one_of(st.just(""), unicode_texts(min_tokens=1, max_tokens=8))),
        timepoints=concrete + vague,
        recurrences=recs,
        reference_time=draw(st.one_of(st.none(), datetimes_utc())),
        metadata=draw(metadata_dicts(max_size=3, max_leaves=6)),
        created_at=draw(datetimes_utc()),
    )


# --- Epistemic nodes, edges, documents, metacontexts, decisions, and agents ---


@st.composite
def topics(draw: st.DrawFn) -> Topic:
    """A valid Topic node with consistent lifecycle state."""
    created_at = draw(datetimes_utc())
    status, superseded_at, lifecycle = _draw_node_lifecycle(draw, created_at)
    description = draw(st.one_of(st.just(""), unicode_texts(min_tokens=1, max_tokens=10)))
    description_reviewed_at = draw(st.one_of(st.none(), datetimes_utc())) if description else None
    return Topic(
        id=draw(_identifiers("topic")),
        content=draw(unicode_texts(min_tokens=1, max_tokens=8)),
        description=description,
        description_reviewed_at=description_reviewed_at,
        source_id=draw(st.one_of(st.none(), _identifiers("seg"))),
        status=status,
        superseded_at=superseded_at,
        lifecycle=lifecycle,
        value=draw(value_signals()),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        extraction_method=draw(st.sampled_from(("unspecified", "llm", "tag", "reflect"))),
        metadata=draw(metadata_dicts(max_size=4, max_leaves=8)),
        created_at=created_at,
    )


@st.composite
def facts(draw: st.DrawFn) -> Fact:
    """A valid Fact node with consistent lifecycle state."""
    created_at = draw(datetimes_utc())
    status, superseded_at, lifecycle = _draw_node_lifecycle(draw, created_at)
    return Fact(
        id=draw(_identifiers("fact")),
        content=draw(unicode_texts(min_tokens=1, max_tokens=10)),
        source_id=draw(_identifiers("seg")),
        claim_kind=draw(st.one_of(st.none(), st.sampled_from(list(ClaimKind)))),
        status=status,
        superseded_at=superseded_at,
        lifecycle=lifecycle,
        value=draw(value_signals()),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        extraction_method=draw(st.sampled_from(("unspecified", "llm", "reflect"))),
        metadata=draw(metadata_dicts(max_size=4, max_leaves=8)),
        created_at=created_at,
    )


@st.composite
def inferences(draw: st.DrawFn) -> Inference:
    """A valid Inference node with consistent lifecycle state."""
    created_at = draw(datetimes_utc())
    status, superseded_at, lifecycle = _draw_node_lifecycle(draw, created_at)
    return Inference(
        id=draw(_identifiers("inf")),
        content=draw(unicode_texts(min_tokens=1, max_tokens=10)),
        source_id=draw(_identifiers("seg")),
        status=status,
        superseded_at=superseded_at,
        lifecycle=lifecycle,
        value=draw(value_signals()),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        extraction_method=draw(st.sampled_from(("unspecified", "llm", "reflect"))),
        metadata=draw(metadata_dicts(max_size=4, max_leaves=8)),
        created_at=created_at,
    )


def epistemic_nodes() -> st.SearchStrategy[EpistemicNode]:
    """Any EpistemicNode: Topic, Fact, or Inference."""
    return st.one_of(topics(), facts(), inferences())


@st.composite
def node_edges(
    draw: st.DrawFn,
    src_ids: Sequence[str] | None = None,
    dst_ids: Sequence[str] | None = None,
    edge_types: Sequence[EdgeType] | None = None,
) -> NodeEdge:
    """A valid NodeEdge, attaching validity intervals only to provenance edges."""
    edge_type = draw(
        st.sampled_from(list(edge_types) if edge_types is not None else list(EdgeType))
    )
    src_id = draw(st.sampled_from(list(src_ids))) if src_ids else draw(_identifiers("node"))
    dst_id = draw(st.sampled_from(list(dst_ids))) if dst_ids else draw(_identifiers("node"))

    label = draw(_short_labels()) if edge_type is EdgeType.RELATED else None
    kind = (
        draw(st.sampled_from(("relationship", "attribution")))
        if edge_type is EdgeType.RELATED
        else "relationship"
    )
    validity = (
        draw(st.lists(validity_intervals(), min_size=0, max_size=3))
        if edge_type in PROVENANCE_EDGE_TYPES
        else []
    )
    created_at = draw(datetimes_utc())
    retired_at = draw(st.one_of(st.none(), datetimes_utc()))
    retired_by = draw(st.one_of(st.none(), judge_refs())) if retired_at is not None else None
    superseded_by = (
        draw(st.one_of(st.none(), _identifiers("edge"))) if retired_at is not None else None
    )

    return NodeEdge(
        id=draw(_identifiers("edge")),
        src_id=src_id,
        dst_id=dst_id,
        type=edge_type,
        label=label,
        kind=kind,
        weight=draw(
            st.floats(
                min_value=0.0,
                max_value=10.0,
                allow_nan=False,
                allow_infinity=False,
                allow_subnormal=False,
            )
        ),
        validity=validity,
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        retired_at=retired_at,
        retired_by=retired_by,
        superseded_by=superseded_by,
        metadata=draw(metadata_dicts(max_size=3, max_leaves=6)),
        created_at=created_at,
    )


@st.composite
def raw_documents(draw: st.DrawFn) -> RawDocument:
    """A RawDocument with rich Unicode content and optional imprecise publication date."""
    return RawDocument(
        id=draw(_identifiers("doc")),
        content=draw(unicode_texts(min_tokens=0, max_tokens=16)),
        source=draw(
            st.one_of(
                st.none(),
                st.sampled_from(("notes.md", "ISSUES.md", "memo.txt", "transcript.log")),
                _short_labels(),
            )
        ),
        source_type=draw(st.one_of(st.none(), st.sampled_from(("document", "api", "chat")))),
        published_at=draw(st.one_of(st.none(), imprecise_instants())),
        metadata=draw(metadata_dicts(max_size=4, max_leaves=8)),
        created_at=draw(datetimes_utc()),
    )


@st.composite
def segments(
    draw: st.DrawFn,
    source_id: str | None = None,
) -> Segment:
    """A Segment whose span_end equals span_start + len(text)."""
    text = draw(unicode_texts(min_tokens=0, max_tokens=12))
    span_start = draw(st.integers(min_value=0, max_value=10_000))
    return Segment(
        id=draw(_identifiers("seg")),
        source_id=source_id if source_id is not None else draw(_identifiers("doc")),
        text=text,
        span_start=span_start,
        span_end=span_start + len(text),
        metadata=draw(metadata_dicts(max_size=3, max_leaves=6)),
        created_at=draw(datetimes_utc()),
    )


@st.composite
def metacontexts(draw: st.DrawFn) -> Metacontext:
    """A Metacontext with status, optional description, and value signal."""
    created_at = draw(datetimes_utc())
    status = draw(st.sampled_from(list(NodeStatus)))
    superseded_at = (
        None
        if status is NodeStatus.ACTIVE
        else created_at
        + draw(st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=365)))
    )
    return Metacontext(
        id=draw(_identifiers("mc")),
        content=draw(unicode_texts(min_tokens=1, max_tokens=8)),
        description=draw(st.one_of(st.just(""), unicode_texts(min_tokens=1, max_tokens=10))),
        status=status,
        superseded_at=superseded_at,
        value=draw(value_signals()),
        metadata=draw(metadata_dicts(max_size=4, max_leaves=8)),
        created_at=created_at,
    )


@st.composite
def decision_records(draw: st.DrawFn) -> DecisionRecord:
    """A DecisionRecord covering any DecisionKind with bounded certainty."""
    return DecisionRecord(
        id=draw(_identifiers("dec")),
        kind=draw(st.sampled_from(list(DecisionKind))),
        subject_ids=draw(st.lists(_identifiers("node"), min_size=0, max_size=4)),
        covers=draw(st.lists(_short_labels(), min_size=0, max_size=3)),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        decided_at=draw(datetimes_utc()),
        certainty=draw(st.one_of(st.none(), _SAFE_UNIT_FLOATS)),
        certainty_basis=draw(st.one_of(st.none(), _short_labels())),
        reviews=draw(st.one_of(st.none(), _identifiers("dec"))),
        supersedes=draw(st.one_of(st.none(), _identifiers("dec"))),
        metacontext=draw(st.one_of(st.none(), _identifiers("mc"))),
        at_round=draw(st.one_of(st.none(), st.integers(min_value=0, max_value=100))),
    )


@st.composite
def relation_labels(draw: st.DrawFn) -> RelationLabel:
    """A RelationLabel vocabulary entry."""
    return RelationLabel(
        id=draw(_identifiers("rel")),
        name=draw(
            st.one_of(
                st.sampled_from(("published_by", "authored_by", "works_for", "depends_on")),
                st.text(alphabet=_KEY_REST, min_size=1, max_size=16),
            )
        ),
        kind=draw(st.sampled_from(("relationship", "attribution"))),
        description=draw(st.one_of(st.just(""), unicode_texts(min_tokens=1, max_tokens=8))),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        metadata=draw(metadata_dicts(max_size=3, max_leaves=6)),
        created_at=draw(datetimes_utc()),
    )


@st.composite
def relation_verdicts(
    draw: st.DrawFn,
    label_ids: Sequence[str] | None = None,
) -> RelationVerdict:
    """A RelationVerdict over a sorted pair of distinct label IDs."""
    if label_ids is not None and len(label_ids) >= 2:
        a, b = draw(st.lists(st.sampled_from(list(label_ids)), min_size=2, max_size=2, unique=True))
    else:
        a = draw(_identifiers("rel"))
        b = draw(_identifiers("rel"))
        if a == b:
            b = f"{b}-b"
    return RelationVerdict(
        id=draw(_identifiers("rv")),
        label_ids=list(relation_pair_key(a, b)),
        verdict=draw(st.sampled_from(("distinct", "synonymous", "reopened"))),
        because=draw(unicode_texts(min_tokens=1, max_tokens=8)),
        judged_by=draw(st.one_of(st.none(), judge_refs())),
        decided_at=draw(datetimes_utc()),
    )


@st.composite
def agents(draw: st.DrawFn) -> Agent:
    """An Agent with sha256-matched description digests and ordered retirement episodes."""
    agent_id = draw(_identifiers("agent"))
    former_ids = [
        fid
        for fid in draw(st.lists(_identifiers("former"), min_size=0, max_size=3, unique=True))
        if fid != agent_id
    ]
    authorised_at = draw(datetimes_utc())

    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    if draw(st.booleans()):
        first_seen_at = authorised_at + draw(
            st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365))
        )
        last_seen_at = first_seen_at + draw(
            st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=365))
        )

    descriptions: list[AgentDescription] = []
    desc_cursor = authorised_at
    seen_texts = draw(
        st.lists(unicode_texts(min_tokens=1, max_tokens=8), min_size=0, max_size=3, unique=True)
    )
    for text in seen_texts:
        desc_cursor = desc_cursor + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=180))
        )
        confirmed_at = (
            desc_cursor + draw(st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=30)))
            if draw(st.booleans())
            else None
        )
        descriptions.append(
            AgentDescription(
                digest=description_digest(text),
                text=text,
                recorded_at=desc_cursor,
                confirmed_at=confirmed_at,
            )
        )

    retirements: list[RetirementEpisode] = []
    ret_cursor = authorised_at
    n_closed_ret = draw(st.integers(min_value=0, max_value=2))
    for _ in range(n_closed_ret):
        retired_at = ret_cursor + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=180))
        )
        reinstated_at = retired_at + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=180))
        )
        retirements.append(RetirementEpisode(retired_at=retired_at, reinstated_at=reinstated_at))
        ret_cursor = reinstated_at
    if draw(st.booleans()):
        retired_at = ret_cursor + draw(
            st.timedeltas(min_value=timedelta(seconds=1), max_value=timedelta(days=180))
        )
        retirements.append(RetirementEpisode(retired_at=retired_at, reinstated_at=None))

    return Agent(
        id=agent_id,
        name=draw(st.one_of(st.just(""), _short_labels())),
        former_ids=former_ids,
        descriptions=descriptions,
        authorised_at=authorised_at,
        first_seen_at=first_seen_at,
        last_seen_at=last_seen_at,
        retirements=retirements,
    )


@st.composite
def seats(draw: st.DrawFn) -> Seat:
    """A Seat with optional session, client name/version, and model fields."""
    return Seat(
        session_id=draw(st.one_of(st.none(), _identifiers("sess"))),
        client_name=draw(st.one_of(st.none(), st.sampled_from(("claude-code", "cursor", "cli")))),
        client_version=draw(st.one_of(st.none(), st.sampled_from(("1.0.0", "2.1.3", "0.9.0")))),
        model=draw(
            st.one_of(
                st.none(),
                st.sampled_from(("claude-opus-4-6", "claude-sonnet-4-6", "gemini-2.5-pro")),
            )
        ),
    )


@st.composite
def judge_confirmations(draw: st.DrawFn) -> JudgeConfirmation:
    """A JudgeConfirmation with a complete seat and UTC confirmation timestamp."""
    return JudgeConfirmation(
        session_id=draw(_identifiers("sess")),
        agent_id=draw(_identifiers("agent")),
        client_name=draw(st.one_of(st.none(), st.sampled_from(("claude-code", "cursor", "cli")))),
        client_version=draw(st.one_of(st.none(), st.sampled_from(("1.0.0", "2.1.3", "0.9.0")))),
        model=draw(st.sampled_from(("claude-opus-4-6", "claude-sonnet-4-6", "gemini-2.5-pro"))),
        confirmed_at=draw(datetimes_utc()),
    )


# --- Small directed graphs ---


@st.composite
def small_directed_graphs(
    draw: st.DrawFn,
    min_nodes: int = 1,
    max_nodes: int = 7,
    allow_self_loops: bool = False,
    allow_duplicates: bool = False,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Return (node_ids, edges) where edges are (src, dst) pairs over node_ids."""
    n = draw(st.integers(min_value=min_nodes, max_value=max_nodes))
    node_ids = [f"n{i}" for i in range(n)]
    possible_edges = [
        (src, dst) for src in node_ids for dst in node_ids if allow_self_loops or src != dst
    ]
    if not possible_edges:
        return node_ids, []
    max_edges = min(len(possible_edges), 40)
    edges = draw(
        st.lists(
            st.sampled_from(possible_edges),
            min_size=0,
            max_size=max_edges,
            unique=not allow_duplicates,
        )
    )
    return node_ids, edges
