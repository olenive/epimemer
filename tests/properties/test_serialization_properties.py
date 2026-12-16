"""Hypothesis property tests for storage normalization, validation, settings, and bundles.

Covers five invariants:
1. `drop_none_values` and `normalize_for_storage` remove None-valued dict keys at every depth,
   preserve None elements in lists, are idempotent, and do not mutate inputs.
2. `validate_graph_name` accepts exactly 1..64 ASCII identifier characters (`[A-Za-z0-9_-]`)
   and rejects empty, overlong, or metacharacter-bearing strings.
3. Settings resolution (`resolve_merge_settings`, `resolve_deferral_settings`,
   `resolve_warning_policy`) falls through on None, applies non-None overrides, clamps
   deferrals to `MAX_DEFERRAL_CAP`, and isolates map copies.
4. `default_bundle_name` and `stale_bundles` match only compressed dated tarballs for the
   named graph, keep the newest `keep` entries, preserve input paths verbatim, and refuse
   non-positive `keep`.
5. Exporting, archiving, reading, importing, and re-exporting a populated graph on
   `InMemoryStorage` is byte-identical across every section and produces deterministic archives.
"""

from __future__ import annotations

import asyncio
import copy
import re
import string
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel

from epimemer.core.advisories import AdvisoryAction, AdvisoryKind, WarningPolicy
from epimemer.core.types import (
    Agent,
    DecisionRecord,
    EpistemicNode,
    Metacontext,
    NodeEdge,
    RawDocument,
    RelationLabel,
    RelationVerdict,
    Segment,
    Timeline,
)
from epimemer.embeddings.mock import MockEmbeddingProvider
from epimemer.pipelines.transfer import (
    BUNDLE_SUFFIX,
    GraphSettings,
    _dated_bundle,
    _tar_bytes,
    bundle_bytes,
    default_bundle_name,
    export_graph,
    import_graph,
    read_bundle,
    stale_bundles,
    write_bundle,
)
from epimemer.storage.memory import InMemoryStorage
from epimemer.storage.protocol import (
    GRAPH_NAME_PATTERN,
    MAX_DEFERRAL_CAP,
    DeferralOverrides,
    DeferralSettings,
    MergeOverrides,
    MergeSettings,
    WarningOverrides,
    clamped_deferral_overrides,
    drop_none_values,
    normalize_for_storage,
    resolve_deferral_settings,
    resolve_merge_settings,
    resolve_warning_policy,
    validate_graph_name,
)
from tests.strategies import (
    agents,
    datetimes_utc,
    decision_records,
    epistemic_nodes,
    facts,
    inferences,
    metacontexts,
    metadata_dicts,
    node_edges,
    ordering_constraints,
    raw_documents,
    relation_labels,
    relation_verdicts,
    segments,
    timelines,
    timepoints,
    topics,
)

_VALID_GRAPH_ALPHABET = string.ascii_letters + string.digits + "_-"
_VALID_GRAPH_SET = frozenset(_VALID_GRAPH_ALPHABET)

_DANGEROUS_GRAPH_CHARS: tuple[str, ...] = (
    "`",
    "'",
    '"',
    ";",
    " ",
    "\t",
    "\n",
    "\r",
    "\x00",
    "/",
    "\\",
    ".",
    "$",
    "*",
    "?",
    "(",
    ")",
    "[",
    "]",
    "{",
    "}",
    ":",
    ",",
    "é",
    "記憶",
    "Ω",
)

_DATE_STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2})" + re.escape(BUNDLE_SUFFIX) + r"$")


# --- Helpers and strategies ---


def _valid_graph_names(min_size: int = 1, max_size: int = 64) -> st.SearchStrategy[str]:
    return st.text(alphabet=_VALID_GRAPH_ALPHABET, min_size=min_size, max_size=max_size)


@st.composite
def _aware_datetimes(draw: st.DrawFn) -> datetime:
    """UTC and fixed-offset aware datetimes within safe year bounds."""
    base = draw(datetimes_utc(min_year=1970, max_year=2100))
    if draw(st.booleans()):
        return base
    quarter_hours = draw(st.integers(min_value=-48, max_value=56))
    offset = timezone(timedelta(minutes=quarter_hours * 15))
    return base.astimezone(offset)


def _contains_none_dict_value(value: Any) -> bool:
    """True if any dict reachable through dicts, lists, or Pydantic models has a None value."""
    if isinstance(value, BaseModel):
        return any(
            _contains_none_dict_value(getattr(value, name)) for name in type(value).model_fields
        )
    if isinstance(value, dict):
        return any(v is None or _contains_none_dict_value(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_none_dict_value(item) for item in value)
    return False


def _assert_cleaned_matches_original(original: Any, cleaned: Any) -> None:
    """Independent structural specification for `drop_none_values` and `normalize_for_storage`."""
    if isinstance(original, BaseModel):
        assert type(cleaned) is type(original)
        for name in type(original).model_fields:
            _assert_cleaned_matches_original(getattr(original, name), getattr(cleaned, name))
        return
    if isinstance(original, dict):
        assert isinstance(cleaned, dict)
        expected_keys = {k for k, v in original.items() if v is not None}
        assert set(cleaned.keys()) == expected_keys
        for key in expected_keys:
            _assert_cleaned_matches_original(original[key], cleaned[key])
        return
    if isinstance(original, list):
        assert isinstance(cleaned, list)
        assert len(cleaned) == len(original)
        for orig_item, clean_item in zip(original, cleaned, strict=True):
            if orig_item is None:
                assert clean_item is None
            else:
                _assert_cleaned_matches_original(orig_item, clean_item)
        return
    assert type(cleaned) is type(original)
    assert cleaned == original


def _extract_bundle_date(entry: str) -> str:
    basename = entry.rstrip("/").rsplit("/", 1)[-1]
    match = _DATE_STAMP_RE.search(basename)
    assert match is not None, f"expected dated bundle name, got {entry!r}"
    return match.group(1)


class _SmallGraphSpec(BaseModel):
    """Generated graph payload for end-to-end bundle round-trip tests."""

    graph_name: str
    exported_at: datetime
    metacontexts: list[Metacontext]
    agents: list[Agent]
    approved_agents: list[str]
    documents: list[RawDocument]
    segments: list[Segment]
    nodes: list[EpistemicNode]
    edges: list[NodeEdge]
    decisions: list[DecisionRecord]
    relation_labels: list[RelationLabel]
    relation_verdicts: list[RelationVerdict]
    timelines: list[Timeline]
    settings: GraphSettings


def _deferral_int() -> st.SearchStrategy[int]:
    return st.one_of(
        st.sampled_from((1, 2, MAX_DEFERRAL_CAP - 1, MAX_DEFERRAL_CAP, MAX_DEFERRAL_CAP + 1)),
        st.integers(min_value=1, max_value=MAX_DEFERRAL_CAP * 4),
    )


@st.composite
def _warning_overrides_strategy(draw: st.DrawFn) -> WarningOverrides:
    return WarningOverrides(
        surface=draw(st.one_of(st.none(), st.booleans())),
        default_action=draw(st.one_of(st.none(), st.sampled_from(list(AdvisoryAction)))),
        by_kind=draw(
            st.dictionaries(
                st.sampled_from(list(AdvisoryKind)),
                st.sampled_from(list(AdvisoryAction)),
                max_size=len(AdvisoryKind),
            )
        ),
    )


@st.composite
def _warning_policy_strategy(draw: st.DrawFn) -> WarningPolicy:
    return WarningPolicy(
        surface=draw(st.booleans()),
        default_action=draw(st.sampled_from(list(AdvisoryAction))),
        by_kind=draw(
            st.dictionaries(
                st.sampled_from(list(AdvisoryKind)),
                st.sampled_from(list(AdvisoryAction)),
                max_size=len(AdvisoryKind),
            )
        ),
    )


@st.composite
def _small_graph_specs(draw: st.DrawFn) -> _SmallGraphSpec:
    """Build a small but rich graph covering every bundle section."""
    graph_name = draw(_valid_graph_names(min_size=1, max_size=24))
    exported_at = draw(datetimes_utc())

    n_mcs = draw(st.integers(min_value=1, max_value=3))
    mc_list = [draw(metacontexts()).model_copy(update={"id": f"mc-{i}"}) for i in range(n_mcs)]

    n_agents = draw(st.integers(min_value=0, max_value=3))
    agent_list = [draw(agents()).model_copy(update={"id": f"agent-{i}"}) for i in range(n_agents)]
    agent_ids = [a.id for a in agent_list]
    extra_approved = draw(
        st.lists(
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=8).map(
                lambda s: f"approved-{s}"
            ),
            min_size=0,
            max_size=2,
            unique=True,
        )
    )
    chosen_existing = (
        draw(st.lists(st.sampled_from(agent_ids), min_size=0, max_size=len(agent_ids), unique=True))
        if agent_ids
        else []
    )
    approved_agents = list(dict.fromkeys(chosen_existing + extra_approved))

    n_docs = draw(st.integers(min_value=0, max_value=3))
    doc_list = [draw(raw_documents()).model_copy(update={"id": f"doc-{i}"}) for i in range(n_docs)]
    doc_ids = [d.id for d in doc_list]

    n_segs = draw(st.integers(min_value=0, max_value=4))
    seg_list = [
        draw(segments(source_id=draw(st.sampled_from(doc_ids)) if doc_ids else None)).model_copy(
            update={"id": f"seg-{i}"}
        )
        for i in range(n_segs)
    ]

    n_nodes = draw(st.integers(min_value=1, max_value=5))
    node_list: list[EpistemicNode] = [
        draw(epistemic_nodes()).model_copy(update={"id": f"node-{i}"}) for i in range(n_nodes)
    ]
    node_ids = [n.id for n in node_list]

    n_edges = draw(st.integers(min_value=0, max_value=5))
    edge_list = [
        draw(node_edges(src_ids=node_ids, dst_ids=node_ids)).model_copy(update={"id": f"edge-{i}"})
        for i in range(n_edges)
    ]

    n_decisions = draw(st.integers(min_value=0, max_value=3))
    decision_list = [
        draw(decision_records()).model_copy(update={"id": f"dec-{i}"}) for i in range(n_decisions)
    ]

    n_labels = draw(st.integers(min_value=0, max_value=4))
    raw_labels = [
        draw(relation_labels()).model_copy(update={"id": f"rel-{i}", "name": f"rel_name_{i}"})
        for i in range(n_labels)
    ]
    label_ids = [lbl.id for lbl in raw_labels]

    n_verdicts = draw(st.integers(min_value=0, max_value=3))
    verdict_list = [
        draw(relation_verdicts(label_ids=label_ids if len(label_ids) >= 2 else None)).model_copy(
            update={"id": f"rv-{i}"}
        )
        for i in range(n_verdicts)
    ]

    n_timelines = draw(st.integers(min_value=0, max_value=2))
    timeline_list: list[Timeline] = []
    for i in range(n_timelines):
        tl = draw(timelines(max_points=4, max_recurrences=2)).model_copy(update={"id": f"tl-{i}"})
        if len(tl.timepoints) >= 2:
            tp_ids = [tp.id for tp in tl.timepoints]
            n_constraints = draw(st.integers(min_value=0, max_value=2))
            constraints = [
                draw(ordering_constraints(point_ids=tp_ids)).model_copy(
                    update={"id": f"oc-{i}-{j}"}
                )
                for j in range(n_constraints)
            ]
            tl = tl.model_copy(update={"constraints": constraints})
        timeline_list.append(tl)

    graph_settings = GraphSettings(
        require_judge=draw(st.one_of(st.none(), st.booleans())),
        reflect_threshold_override=draw(
            st.one_of(st.none(), st.integers(min_value=1, max_value=100))
        ),
        backup_threshold_override=draw(
            st.one_of(st.none(), st.integers(min_value=1, max_value=100))
        ),
        stores_since_reflect=draw(st.integers(min_value=0, max_value=200)),
        reflect_round=draw(st.integers(min_value=0, max_value=200)),
        stores_since_backup=draw(st.integers(min_value=0, max_value=200)),
        merge_overrides=MergeOverrides(
            undo_depth=draw(st.one_of(st.none(), st.integers(min_value=0, max_value=50))),
            cycle_limit=draw(st.one_of(st.none(), st.integers(min_value=0, max_value=50))),
        ),
        deferral_overrides=DeferralOverrides(
            first_wait=draw(st.one_of(st.none(), _deferral_int())),
            cap=draw(st.one_of(st.none(), _deferral_int())),
        ),
        warning_overrides=draw(_warning_overrides_strategy()),
    )

    return _SmallGraphSpec(
        graph_name=graph_name,
        exported_at=exported_at,
        metacontexts=mc_list,
        agents=agent_list,
        approved_agents=approved_agents,
        documents=doc_list,
        segments=seg_list,
        nodes=node_list,
        edges=edge_list,
        decisions=decision_list,
        relation_labels=raw_labels,
        relation_verdicts=verdict_list,
        timelines=timeline_list,
        settings=graph_settings,
    )


async def _seed_graph(store: InMemoryStorage, spec: _SmallGraphSpec) -> None:
    await store.connect()
    await store.switch_database(spec.graph_name)
    for mc in spec.metacontexts:
        await store.store_metacontext(mc)
    for agent in spec.agents:
        await store.upsert_agent(agent)
    await store.set_approved_agent_ids(list(spec.approved_agents))
    for doc in spec.documents:
        await store.store_document(doc)
    for seg in spec.segments:
        await store.store_segment(seg)
    for node in spec.nodes:
        await store.store_node(node)
    for edge in spec.edges:
        await store.store_edge(edge)
    for dec in spec.decisions:
        await store.record_decision(dec)
    for lbl in spec.relation_labels:
        await store.store_relation_label(lbl)
    for verdict in spec.relation_verdicts:
        await store.record_relation_verdict(verdict)
    for tl in spec.timelines:
        await store.store_timeline(tl)
    await store.set_require_judge(spec.settings.require_judge)
    await store.set_reflect_threshold_override(spec.settings.reflect_threshold_override)
    await store.set_backup_threshold_override(spec.settings.backup_threshold_override)
    await store.set_reflect_counter(spec.settings.stores_since_reflect)
    await store.set_reflect_round(spec.settings.reflect_round)
    await store.set_backup_counter(spec.settings.stores_since_backup)
    await store.set_merge_overrides(spec.settings.merge_overrides)
    await store.set_deferral_overrides(spec.settings.deferral_overrides)
    await store.set_warning_overrides(spec.settings.warning_overrides)


# --- 1. drop_none_values and normalize_for_storage ---


@given(data=metadata_dicts(max_size=6, max_leaves=16))
def test_drop_none_values_recursive_spec_idempotence_and_no_mutation(data: dict[str, Any]) -> None:
    """`drop_none_values` drops None dict keys recursively, keeps list Nones, and never mutates."""
    snapshot = copy.deepcopy(data)

    cleaned = drop_none_values(data)

    assert data == snapshot
    assert not _contains_none_dict_value(cleaned)
    _assert_cleaned_matches_original(snapshot, cleaned)
    assert drop_none_values(cleaned) == cleaned


@given(
    items=st.lists(
        st.one_of(
            st.none(),
            st.booleans(),
            st.integers(min_value=-1000, max_value=1000),
            metadata_dicts(max_size=4, max_leaves=8),
        ),
        min_size=1,
        max_size=8,
    )
)
def test_drop_none_values_preserves_none_elements_inside_lists(items: list[Any]) -> None:
    """List positions and None elements inside lists survive while nested dict Nones are dropped."""
    snapshot = copy.deepcopy(items)

    cleaned = drop_none_values(items)

    assert items == snapshot
    assert len(cleaned) == len(snapshot)
    for index, orig in enumerate(snapshot):
        if orig is None:
            assert cleaned[index] is None
    assert not _contains_none_dict_value(cleaned)
    _assert_cleaned_matches_original(snapshot, cleaned)
    assert drop_none_values(cleaned) == cleaned


@given(
    model=st.one_of(
        topics(),
        facts(),
        inferences(),
        node_edges(),
        raw_documents(),
        segments(),
        metacontexts(),
        timelines(max_points=5, max_recurrences=2),
    )
)
def test_normalize_for_storage_idempotent_clean_and_non_mutating(model: BaseModel) -> None:
    """`normalize_for_storage` is idempotent, removes nested dict Nones, and never mutates input."""
    snapshot = copy.deepcopy(model)

    once = normalize_for_storage(model)
    twice = normalize_for_storage(once)

    assert model == snapshot
    assert type(once) is type(model)
    assert twice == once
    assert not _contains_none_dict_value(once)
    _assert_cleaned_matches_original(snapshot, once)


@given(
    tl=timelines(max_points=4),
    tp=timepoints(),
    extra_meta=metadata_dicts(max_size=4, max_leaves=8),
)
def test_normalize_for_storage_cleans_nested_timepoint_metadata(
    tl: Timeline,
    tp: Any,
    extra_meta: dict[str, Any],
) -> None:
    """Nested `Timepoint.metadata` inside a `Timeline` drops dict Nones and keeps list Nones."""
    dirty_tp_meta = {
        **extra_meta,
        "drop_top": None,
        "nested": {"drop_inner": None, "keep_list": [None, {"drop_deep": None, "keep": 1}, None]},
    }
    dirty_tp = tp.model_copy(update={"id": "tp-dirty", "metadata": dirty_tp_meta})
    dirty_tl = tl.model_copy(
        update={
            "timepoints": [*tl.timepoints, dirty_tp],
            "metadata": {**tl.metadata, "tl_drop": None},
        }
    )
    snapshot = copy.deepcopy(dirty_tl)

    cleaned = normalize_for_storage(dirty_tl)

    assert dirty_tl == snapshot
    assert "tl_drop" in dirty_tl.metadata
    assert "drop_top" in dirty_tl.timepoints[-1].metadata
    assert not _contains_none_dict_value(cleaned)
    assert cleaned.timepoints[-1].metadata["nested"]["keep_list"] == [None, {"keep": 1}, None]
    assert normalize_for_storage(cleaned) == cleaned
    _assert_cleaned_matches_original(snapshot, cleaned)


# --- 2. validate_graph_name ---


@given(name=_valid_graph_names(min_size=1, max_size=64))
def test_validate_graph_name_accepts_valid_identifiers(name: str) -> None:
    """Every 1..64 char string from `[A-Za-z0-9_-]` is accepted and returned unchanged."""
    assert GRAPH_NAME_PATTERN.fullmatch(name) is not None
    assert validate_graph_name(name) == name


@given(
    name=st.one_of(
        st.just(""),
        _valid_graph_names(min_size=65, max_size=128),
    )
)
def test_validate_graph_name_rejects_empty_and_overlong(name: str) -> None:
    """Empty strings and names longer than 64 characters raise `ValueError`."""
    with pytest.raises(ValueError):
        validate_graph_name(name)


@given(
    prefix=_valid_graph_names(min_size=0, max_size=31),
    bad_char=st.one_of(
        st.sampled_from(_DANGEROUS_GRAPH_CHARS),
        st.characters().filter(lambda ch: ch not in _VALID_GRAPH_SET),
    ),
    suffix=_valid_graph_names(min_size=0, max_size=31),
)
def test_validate_graph_name_rejects_disallowed_characters(
    prefix: str,
    bad_char: str,
    suffix: str,
) -> None:
    """Any character outside `[A-Za-z0-9_-]` causes rejection even within length bounds."""
    candidate = f"{prefix}{bad_char}{suffix}"
    assert 1 <= len(candidate) <= 64
    with pytest.raises(ValueError):
        validate_graph_name(candidate)


@given(candidate=st.text(min_size=0, max_size=80))
def test_validate_graph_name_matches_specification(candidate: str) -> None:
    """`validate_graph_name` accepts a string iff it is 1..64 chars of `[A-Za-z0-9_-]`."""
    is_valid = 1 <= len(candidate) <= 64 and all(ch in _VALID_GRAPH_SET for ch in candidate)
    if is_valid:
        assert validate_graph_name(candidate) == candidate
    else:
        with pytest.raises(ValueError):
            validate_graph_name(candidate)


# --- 3. Settings resolution ---


@given(
    default_undo=st.integers(min_value=0, max_value=100),
    default_cycle=st.integers(min_value=0, max_value=100),
    overrides=st.one_of(
        st.none(),
        st.builds(
            MergeOverrides,
            undo_depth=st.one_of(st.none(), st.integers(min_value=0, max_value=100)),
            cycle_limit=st.one_of(st.none(), st.integers(min_value=0, max_value=100)),
        ),
    ),
)
def test_resolve_merge_settings_fallback_and_override(
    default_undo: int,
    default_cycle: int,
    overrides: MergeOverrides | None,
) -> None:
    """None merge overrides fall through to defaults; non-None values override field by field."""
    defaults = MergeSettings(undo_depth=default_undo, cycle_limit=default_cycle)

    resolved = resolve_merge_settings(overrides, defaults)

    expected_undo = (
        default_undo if overrides is None or overrides.undo_depth is None else overrides.undo_depth
    )
    expected_cycle = (
        default_cycle
        if overrides is None or overrides.cycle_limit is None
        else overrides.cycle_limit
    )
    assert resolved == MergeSettings(undo_depth=expected_undo, cycle_limit=expected_cycle)


@given(
    default_first=_deferral_int(),
    default_cap=_deferral_int(),
    overrides=st.one_of(
        st.none(),
        st.builds(
            DeferralOverrides,
            first_wait=st.one_of(st.none(), _deferral_int()),
            cap=st.one_of(st.none(), _deferral_int()),
        ),
    ),
)
def test_resolve_deferral_settings_fallback_override_and_clamp(
    default_first: int,
    default_cap: int,
    overrides: DeferralOverrides | None,
) -> None:
    """Deferral resolution falls through on None, applies overrides, and clamps to the cap."""
    defaults = DeferralSettings(first_wait=default_first, cap=default_cap)

    resolved = resolve_deferral_settings(overrides, defaults)

    raw_first = (
        default_first if overrides is None or overrides.first_wait is None else overrides.first_wait
    )
    raw_cap = default_cap if overrides is None or overrides.cap is None else overrides.cap
    assert resolved.first_wait == min(raw_first, MAX_DEFERRAL_CAP)
    assert resolved.cap == min(raw_cap, MAX_DEFERRAL_CAP)
    assert 1 <= resolved.first_wait <= MAX_DEFERRAL_CAP
    assert 1 <= resolved.cap <= MAX_DEFERRAL_CAP

    if overrides is not None:
        clamped = clamped_deferral_overrides(overrides)
        expected_clamped = {
            field: value
            for field, value in (
                ("first_wait", overrides.first_wait),
                ("cap", overrides.cap),
            )
            if value is not None and value > MAX_DEFERRAL_CAP
        }
        assert clamped == expected_clamped


@given(
    default=_warning_policy_strategy(),
    overrides=st.one_of(st.none(), _warning_overrides_strategy()),
)
def test_resolve_warning_policy_fallback_merge_and_isolation(
    default: WarningPolicy,
    overrides: WarningOverrides | None,
) -> None:
    """Warning policy resolution falls through on None, merges `by_kind`, and copies maps."""
    default_snapshot = copy.deepcopy(default)
    overrides_snapshot = copy.deepcopy(overrides)

    resolved = resolve_warning_policy(overrides, default)

    if overrides is None:
        assert resolved == default
    else:
        assert resolved.surface == (
            default.surface if overrides.surface is None else overrides.surface
        )
        assert resolved.default_action == (
            default.default_action if overrides.default_action is None else overrides.default_action
        )
        assert resolved.by_kind == {**default.by_kind, **overrides.by_kind}

    resolved.by_kind[AdvisoryKind.DISJOINT_PREMISES] = AdvisoryAction.FLAG
    assert default == default_snapshot
    assert overrides == overrides_snapshot


# --- 4. default_bundle_name and stale_bundles ---


@given(graph=_valid_graph_names(min_size=1, max_size=32), at=_aware_datetimes())
def test_default_bundle_name_matches_dated_pattern_only_when_compressed(
    graph: str,
    at: datetime,
) -> None:
    """Compressed default names match `_dated_bundle(graph)` and plain names never match."""
    compressed = default_bundle_name(graph, at, plain=False)
    plain = default_bundle_name(graph, at, plain=True)
    expected_date = at.astimezone(UTC).date().isoformat()

    assert _dated_bundle(graph).fullmatch(compressed) is not None
    assert _dated_bundle(graph).fullmatch(plain) is None
    assert compressed == f"{graph}-{expected_date}{BUNDLE_SUFFIX}"
    assert plain == f"{graph}-{expected_date}{BUNDLE_SUFFIX.removesuffix('.tar.gz')}"


@st.composite
def _stale_bundle_scenarios(
    draw: st.DrawFn,
) -> tuple[str, list[str], list[str], list[str], int]:
    """Generate target bundles, prefix/plain/unrelated distractors, shuffled names, and keep."""
    graph = draw(_valid_graph_names(min_size=1, max_size=20))
    prefixes = ("", "/backups/", "s3://bucket/epimemer/", "gs://archive/daily/")
    dates = draw(
        st.lists(
            st.dates(
                min_value=datetime(2000, 1, 1).date(), max_value=datetime(2050, 12, 31).date()
            ),
            min_size=0,
            max_size=12,
        )
    )
    target_entries = [
        f"{draw(st.sampled_from(prefixes))}{graph}-{day.isoformat()}{BUNDLE_SUFFIX}"
        for day in dates
    ]

    suffix_extensions = ("-archive", "-2026", "_backup", "x", "-v2")
    n_distractors = draw(st.integers(min_value=0, max_value=10))
    distractors: list[str] = []
    for _ in range(n_distractors):
        kind = draw(
            st.sampled_from(("prefix_graph", "plain", "plain_slash", "other_graph", "junk"))
        )
        prefix = draw(st.sampled_from(prefixes))
        day_str = draw(
            st.dates(min_value=datetime(2000, 1, 1).date(), max_value=datetime(2050, 12, 31).date())
        ).isoformat()
        if kind == "prefix_graph":
            other = f"{graph}{draw(st.sampled_from(suffix_extensions))}"
            distractors.append(f"{prefix}{other}-{day_str}{BUNDLE_SUFFIX}")
        elif kind == "plain":
            distractors.append(f"{prefix}{graph}-{day_str}{BUNDLE_SUFFIX.removesuffix('.tar.gz')}")
        elif kind == "plain_slash":
            distractors.append(f"{prefix}{graph}-{day_str}{BUNDLE_SUFFIX.removesuffix('.tar.gz')}/")
        elif kind == "other_graph":
            other = f"other-{graph}"
            distractors.append(f"{prefix}{other}-{day_str}{BUNDLE_SUFFIX}")
        else:
            distractors.append(f"{prefix}{graph}-notes.txt")

    combined = draw(st.permutations(target_entries + distractors))
    keep = draw(st.integers(min_value=1, max_value=10))
    return graph, target_entries, distractors, list(combined), keep


@given(scenario=_stale_bundle_scenarios())
def test_stale_bundles_isolates_graph_and_prunes_oldest(
    scenario: tuple[str, list[str], list[str], list[str], int],
) -> None:
    """`stale_bundles` ignores other graphs and plain dirs, keeps newest `keep`, and keeps paths."""
    graph, target_entries, distractors, names, keep = scenario

    stale = stale_bundles(names, graph, keep)

    distractor_set = set(distractors)
    assert all(entry not in distractor_set for entry in stale)
    assert len(stale) == max(0, len(target_entries) - keep)
    assert Counter(stale) <= Counter(target_entries)

    stale_dates = [_extract_bundle_date(entry) for entry in stale]
    assert stale_dates == sorted(stale_dates)

    remaining = Counter(target_entries) - Counter(stale)
    kept_entries = list(remaining.elements())
    assert len(kept_entries) == min(len(target_entries), keep)

    if stale and kept_entries:
        newest_stale = max(_extract_bundle_date(entry) for entry in stale)
        oldest_kept = min(_extract_bundle_date(entry) for entry in kept_entries)
        assert newest_stale <= oldest_kept
        target_dates = [_extract_bundle_date(entry) for entry in target_entries]
        if len(target_dates) == len(set(target_dates)):
            assert newest_stale < oldest_kept


@given(
    graph=_valid_graph_names(min_size=1, max_size=24),
    keep=st.integers(max_value=0),
    names=st.lists(st.text(max_size=40), max_size=5),
)
def test_stale_bundles_rejects_non_positive_keep(
    graph: str,
    keep: int,
    names: list[str],
) -> None:
    """`stale_bundles` raises `ValueError` whenever `keep < 1`."""
    with pytest.raises(ValueError):
        stale_bundles(names, graph, keep)


# --- 5. Bundle archive round-trip ---


async def _run_bundle_round_trip(spec: _SmallGraphSpec) -> None:
    provider = MockEmbeddingProvider(model_id="mock", dimension=8)
    source = InMemoryStorage(database="staging" if spec.graph_name == "default" else "default")
    await _seed_graph(source, spec)

    first_export = await export_graph(
        source,
        embedding_provider="mock",
        embedding_model_id=provider.model_id,
        exported_at=spec.exported_at,
    )
    first_files = bundle_bytes(first_export)

    archive_one = _tar_bytes(first_files)
    archive_two = _tar_bytes(first_files)
    assert archive_one == archive_two

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        archive_a = tmp / f"a{BUNDLE_SUFFIX}"
        archive_b = tmp / f"b{BUNDLE_SUFFIX}"
        write_bundle(first_export, archive_a)
        write_bundle(first_export, archive_b)

        raw_a = archive_a.read_bytes()
        assert raw_a == archive_b.read_bytes()
        assert raw_a == archive_one

        loaded = read_bundle(archive_a)
        assert bundle_bytes(loaded) == first_files

    target = InMemoryStorage(database="staging" if spec.graph_name == "default" else "default")
    await target.connect()
    report = await import_graph(loaded, target, provider, graph=spec.graph_name)
    assert report.graph == spec.graph_name
    assert report.nodes_embedded == len(spec.nodes)

    await target.switch_database(spec.graph_name)
    second_export = await export_graph(
        target,
        embedding_provider="mock",
        embedding_model_id=provider.model_id,
        exported_at=spec.exported_at,
    )
    second_files = bundle_bytes(second_export)

    assert second_files == first_files
    assert _tar_bytes(second_files) == archive_one


@settings(max_examples=25)
@given(spec=_small_graph_specs())
def test_bundle_round_trip_is_byte_identical_and_deterministic(spec: _SmallGraphSpec) -> None:
    """Export -> archive -> read -> import -> export yields byte-identical sections and tarballs."""
    asyncio.run(_run_bundle_round_trip(spec))
