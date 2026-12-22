"""Property tests for read_budget, config, and pure MCP tool helpers."""

from __future__ import annotations

import copy
import json
import math
import os
import re
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from pydantic import ValidationError

from epimemer.core.types import MERGE_UNDO_KEY
from epimemer.mcp import read_budget as budget
from epimemer.mcp.config import (
    ENV_VARIABLES,
    ENVIRONMENT_ONLY,
    PROJECT_FILE_SETTINGS,
    USER_FILE_SETTINGS,
    ConfigFileError,
    ServerConfig,
    load_config,
    opening_graph,
    read_settings_file,
    resolve_backup_destination,
    resolve_log_file,
)
from epimemer.mcp.tools import (
    REFLECT_CHECKS,
    _node_for_read,
    _node_to_dict,
    _stalled_reflect_advice,
    next_reflect_attempt,
    reflect_selection,
    with_reflect_warning,
)
from epimemer.storage.protocol import MAX_DEFERRAL_CAP, ReflectAttempt, validate_graph_name
from tests.strategies import datetimes_utc, epistemic_nodes, metadata_dicts

_CANONICAL_REFLECT_KEYS: tuple[str, ...] = tuple(key for _, key in REFLECT_CHECKS)
_VALID_REFLECT_ONLY: tuple[str, ...] = (*_CANONICAL_REFLECT_KEYS, "temporal_contradictions")
_METERED_LIST = tuple(sorted(budget.METERED_TOOLS))
_UNMETERED_LIST = tuple(sorted(budget.UNMETERED_TOOLS))


def _render_json(body: dict) -> str:
    return json.dumps({"result": body}, ensure_ascii=False)


# --- Local strategies ---


@st.composite
def _read_limits(
    draw: st.DrawFn,
    min_chars: int = 1,
    max_chars: int = 20_000,
) -> budget.ReadLimits:
    return budget.ReadLimits(
        chars=draw(st.integers(min_value=min_chars, max_value=max_chars)),
        window_seconds=draw(st.integers(min_value=1, max_value=7200)),
    )


@st.composite
def _ordered_reads(
    draw: st.DrawFn,
    *,
    max_now: float = 50_000.0,
    max_entries: int = 12,
    max_size: int = 4000,
) -> tuple[budget.Reads, float]:
    """Non-decreasing monotonic read timestamps with an observation time `now`."""
    n = draw(st.integers(min_value=0, max_value=max_entries))
    t = draw(st.floats(min_value=0.0, max_value=max_now / 2, allow_nan=False, allow_infinity=False))
    reads: budget.Reads = []
    for _ in range(n):
        step = draw(
            st.floats(min_value=0.0, max_value=200.0, allow_nan=False, allow_infinity=False)
        )
        t += step
        size = draw(st.integers(min_value=1, max_value=max_size))
        reads.append((t, size))
    extra = draw(st.floats(min_value=0.0, max_value=500.0, allow_nan=False, allow_infinity=False))
    return reads, t + extra


def _toml_literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    raise TypeError(f"Unsupported TOML literal: {value!r}")


_SAFE_TEXT = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./: ",
    min_size=0,
    max_size=24,
)

_VALID_GRAPH_NAMES = st.from_regex(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,18}", fullmatch=True)

_INVALID_GRAPH_NAMES = st.one_of(
    st.just("../etc/passwd"),
    st.just("a/b"),
    st.just("a\\b"),
    st.just("-leading"),
    st.just("has space"),
    st.just("a.b"),
    st.just("a:b"),
    st.text(alphabet="/\\ .:;*?<>|", min_size=1, max_size=12),
)


@st.composite
def _valid_toml_settings(draw: st.DrawFn, allowed: tuple[str, ...]) -> dict[str, Any]:
    """Generate a dict of valid settings for `allowed`, respecting cross-field rules."""
    pool: dict[str, st.SearchStrategy[Any]] = {
        "storage_backend": st.sampled_from(("memory", "surrealdb", "sqlite", "postgres")),
        "surrealdb_url": _SAFE_TEXT,
        "surrealdb_namespace": _SAFE_TEXT,
        "surrealdb_database": _SAFE_TEXT,
        "sqlite_dir": _SAFE_TEXT,
        "graph": _SAFE_TEXT,
        "embedding_provider": st.sampled_from(("sentence-transformers", "mock")),
        "embedding_model_id": _SAFE_TEXT,
        "embedding_dimension": st.integers(min_value=1, max_value=4096),
        "segmentation_strategy": st.sampled_from(("paragraph", "semantic")),
        "reflect_threshold": st.integers(min_value=0, max_value=1000),
        "merge_undo_depth": st.integers(min_value=1, max_value=64),
        "merge_cycle_limit": st.integers(min_value=1, max_value=64),
        "backup_threshold": st.integers(min_value=0, max_value=1000),
        "backup_destination": _SAFE_TEXT,
        "backup_keep": st.integers(min_value=1, max_value=100),
        "approved_agents": st.one_of(
            _SAFE_TEXT,
            st.lists(_SAFE_TEXT, max_size=4),
        ),
        "require_judge": st.booleans(),
        "record_retrieval": st.booleans(),
        "importance_step": st.floats(
            min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False
        ),
        "tool_timeout_seconds": st.one_of(
            st.integers(min_value=1, max_value=600),
            st.floats(min_value=0.01, max_value=600.0, allow_nan=False, allow_infinity=False),
        ),
        "read_budget_chars": st.integers(min_value=1, max_value=1_000_000),
        "read_budget_window_seconds": st.integers(min_value=1, max_value=86_400),
        "log_level": st.sampled_from(("DEBUG", "INFO", "WARNING", "ERROR")),
        "log_file": _SAFE_TEXT,
        "viz_enabled": st.booleans(),
        "viz_host": _SAFE_TEXT,
        "viz_port": st.integers(min_value=1, max_value=65535),
        "viz_autospawn": st.booleans(),
        "client_state_dir": _SAFE_TEXT,
    }
    chosen_keys = draw(
        st.lists(st.sampled_from(allowed), min_size=0, max_size=min(8, len(allowed)), unique=True)
    )
    data: dict[str, Any] = {}
    for key in chosen_keys:
        if key in ("deferral_first_wait", "deferral_cap"):
            continue
        data[key] = draw(pool[key])

    want_first = "deferral_first_wait" in chosen_keys
    want_cap = "deferral_cap" in chosen_keys
    default_first = ServerConfig().deferral_first_wait
    default_cap = ServerConfig().deferral_cap
    if want_first and want_cap:
        first = draw(st.integers(min_value=1, max_value=MAX_DEFERRAL_CAP))
        cap = draw(st.integers(min_value=first, max_value=MAX_DEFERRAL_CAP))
        data["deferral_first_wait"] = first
        data["deferral_cap"] = cap
    elif want_first:
        data["deferral_first_wait"] = draw(st.integers(min_value=1, max_value=default_cap))
    elif want_cap:
        data["deferral_cap"] = draw(
            st.integers(min_value=default_first, max_value=MAX_DEFERRAL_CAP)
        )
    return data


# --- read_budget pure properties ---


@given(
    tool=st.sampled_from(_METERED_LIST),
    pair=_ordered_reads(),
    limits=_read_limits(min_chars=1, max_chars=8000),
    payload_len=st.integers(min_value=0, max_value=3000),
    reserved=st.integers(min_value=0, max_value=2000),
)
def test_read_response_cap_warning_and_non_mutation(
    tool: str,
    pair: tuple[budget.Reads, float],
    limits: budget.ReadLimits,
    payload_len: int,
    reserved: int,
) -> None:
    reads, now = pair
    reads_snapshot = list(reads)
    result = {"body": "x" * payload_len}
    result_snapshot = copy.deepcopy(result)

    text, updated = budget.read_response(
        tool, reads, result, _render_json, limits, now=now, reserved=reserved
    )

    assert reads == reads_snapshot
    assert result == result_snapshot

    active = [(at, sz) for at, sz in reads if at + limits.window_seconds > now]
    active_sum = sum(sz for _, sz in active)

    if text is None:
        assert updated == active
    else:
        assert updated == [*active, (now, len(text))]
        total = active_sum + reserved + len(text)
        assert total <= limits.chars
        decoded = json.loads(text)["result"]
        has_budget_warning = any(
            w.get("kind") == "read_budget" for w in decoded.get("warnings", [])
        )
        assert has_budget_warning == (2 * total >= limits.chars)
        if has_budget_warning:
            assert decoded["notify_user"] is True
            assert decoded["warnings"][-1]["detail"]["used"] == total


@given(
    tool=st.sampled_from(_UNMETERED_LIST),
    pair=_ordered_reads(),
    limits=_read_limits(),
    payload_len=st.integers(min_value=0, max_value=500),
    reserved=st.integers(min_value=0, max_value=20_000),
)
def test_unmetered_tools_ignore_budget_and_never_mutate(
    tool: str,
    pair: tuple[budget.Reads, float],
    limits: budget.ReadLimits,
    payload_len: int,
    reserved: int,
) -> None:
    reads, now = pair
    reads_snapshot = list(reads)
    result = {"body": "a" * payload_len}

    assert (
        budget.read_refusal(
            tool, reads, limits, now=now, reserved=reserved, render_empty=_render_json
        )
        is None
    )
    text, updated = budget.read_response(
        tool, reads, result, _render_json, limits, now=now, reserved=reserved
    )
    assert text == _render_json(result)
    assert updated == reads_snapshot
    assert reads == reads_snapshot


@given(
    limits=_read_limits(min_chars=1, max_chars=2500),
    occupied=st.integers(min_value=0, max_value=2600),
)
def test_empty_room_limit_matches_fit_exactly(limits: budget.ReadLimits, occupied: int) -> None:
    threshold = budget._empty_room_limit(limits, _render_json)
    expected = (
        occupied < limits.chars and budget._fit({}, _render_json, limits, occupied) is not None
    )
    assert (occupied <= threshold) == expected


@given(
    tool=st.sampled_from(_METERED_LIST),
    pair=_ordered_reads(max_now=10_000.0, max_entries=10, max_size=3000),
    limits=_read_limits(min_chars=1, max_chars=6000),
    with_renderer=st.booleans(),
)
def test_read_refusal_retry_after_is_tight_when_reserved_is_zero(
    tool: str,
    pair: tuple[budget.Reads, float],
    limits: budget.ReadLimits,
    with_renderer: bool,
) -> None:
    reads, now = pair
    reads_snapshot = list(reads)
    render_empty = _render_json if with_renderer else None

    refusal = budget.read_refusal(
        tool, reads, limits, now=now, reserved=0, render_empty=render_empty
    )
    assert reads == reads_snapshot
    if refusal is None:
        return

    assert refusal["notify_user"] is True
    assert refusal["remaining_chars"] >= 0
    wait = refusal.get("retry_after_seconds")
    if wait is None:
        # With no reserved reads, no wait means even an empty window has no room.
        assert (
            budget.read_refusal(tool, [], limits, now=now, reserved=0, render_empty=render_empty)
            is not None
        )
    else:
        assert wait >= 1
        assert (
            budget.read_refusal(
                tool, reads, limits, now=now + wait, reserved=0, render_empty=render_empty
            )
            is None
        )
        assert (
            budget.read_refusal(
                tool, reads, limits, now=now + (wait - 1), reserved=0, render_empty=render_empty
            )
            is not None
        )


@given(
    tool=st.sampled_from(_METERED_LIST),
    pair=_ordered_reads(),
    limits=_read_limits(),
    reserved=st.integers(min_value=0, max_value=30_000),
)
def test_oversized_reply_and_refusal_have_non_negative_remaining_chars(
    tool: str,
    pair: tuple[budget.Reads, float],
    limits: budget.ReadLimits,
    reserved: int,
) -> None:
    reads, now = pair
    reads_snapshot = list(reads)

    reply = budget.oversized_reply(tool, reads, limits, now=now, reserved=reserved)
    assert reads == reads_snapshot
    assert reply["remaining_chars"] >= 0
    assert reply["notify_user"] is True

    refusal = budget.read_refusal(
        tool, reads, limits, now=now, reserved=reserved, render_empty=_render_json
    )
    assert reads == reads_snapshot
    if refusal is not None:
        assert refusal["remaining_chars"] >= 0
        assert refusal["notify_user"] is True
        if reserved > 0:
            assert "in progress" in refusal["refused"]
            assert str(reserved) in refusal["refused"]


# --- read_budget stateful machine ---


class ReadBudgetStateMachine(RuleBasedStateMachine):
    """Models the connection's reservation, settlement, and rolling-window clock."""

    def __init__(self) -> None:
        super().__init__()
        self.limits = budget.ReadLimits(chars=4000, window_seconds=60)
        self.clock = 0.0
        self.reads: budget.Reads = []
        self.in_flight: list[int] = []

    @initialize(
        chars=st.integers(min_value=600, max_value=6000),
        window=st.integers(min_value=1, max_value=300),
    )
    def setup(self, chars: int, window: int) -> None:
        self.limits = budget.ReadLimits(chars=chars, window_seconds=window)
        self.clock = 0.0
        self.reads = []
        self.in_flight = []

    @rule(dt=st.floats(min_value=0.0, max_value=400.0, allow_nan=False, allow_infinity=False))
    def advance_clock(self, dt: float) -> None:
        self.clock += dt

    @rule(
        tool=st.sampled_from(_METERED_LIST),
        payload_len=st.integers(min_value=0, max_value=2500),
    )
    def start_metered_read(self, tool: str, payload_len: int) -> None:
        reserved = sum(self.in_flight)
        refusal = budget.read_refusal(
            tool,
            self.reads,
            self.limits,
            now=self.clock,
            reserved=reserved,
            render_empty=_render_json,
        )
        if refusal is not None:
            assert refusal["remaining_chars"] >= 0
            assert refusal["notify_user"] is True
            if reserved == 0 and "retry_after_seconds" in refusal:
                wait = refusal["retry_after_seconds"]
                assert (
                    budget.read_refusal(
                        tool,
                        self.reads,
                        self.limits,
                        now=self.clock + wait,
                        reserved=0,
                        render_empty=_render_json,
                    )
                    is None
                )
            return

        text, updated = budget.read_response(
            tool,
            self.reads,
            {"body": "x" * payload_len},
            _render_json,
            self.limits,
            now=self.clock,
            reserved=reserved,
        )
        self.reads = updated
        if text is None:
            oversized = budget.oversized_reply(
                tool, self.reads, self.limits, now=self.clock, reserved=reserved
            )
            assert oversized["remaining_chars"] >= 0
            return

        # Reserve until delivery, matching server._run_with_timeout.
        _, size = self.reads.pop()
        assert size == len(text)
        self.in_flight.append(size)

    @precondition(lambda self: bool(self.in_flight))
    @rule(idx=st.integers(min_value=0, max_value=20), sent=st.booleans())
    def settle_read(self, idx: int, sent: bool) -> None:
        pos = idx % len(self.in_flight)
        size = self.in_flight.pop(pos)
        if sent:
            self.reads.append((self.clock, size))

    @rule(
        tool=st.sampled_from(_UNMETERED_LIST),
        payload_len=st.integers(min_value=0, max_value=500),
    )
    def run_unmetered_tool(self, tool: str, payload_len: int) -> None:
        reserved = sum(self.in_flight)
        before = list(self.reads)
        assert (
            budget.read_refusal(
                tool,
                self.reads,
                self.limits,
                now=self.clock,
                reserved=reserved,
                render_empty=_render_json,
            )
            is None
        )
        body = {"ok": "y" * payload_len}
        text, after = budget.read_response(
            tool, self.reads, body, _render_json, self.limits, now=self.clock, reserved=reserved
        )
        assert text == _render_json(body)
        assert after == before

    @invariant()
    def active_plus_reserved_never_exceeds_limit(self) -> None:
        active = [
            entry for entry in self.reads if entry[0] + self.limits.window_seconds > self.clock
        ]
        active_chars = sum(size for _, size in active)
        reserved = sum(self.in_flight)
        assert reserved >= 0
        assert active_chars + reserved <= self.limits.chars
        timestamps = [at for at, _ in self.reads]
        assert timestamps == sorted(timestamps)


TestReadBudgetLifecycle = ReadBudgetStateMachine.TestCase
TestReadBudgetLifecycle.settings = settings(
    max_examples=40,
    stateful_step_count=25,
    deadline=None,
)


# --- config properties ---


@given(
    allowed=st.sampled_from((PROJECT_FILE_SETTINGS, USER_FILE_SETTINGS)),
    data=st.data(),
)
@settings(max_examples=60, deadline=None)
def test_read_settings_file_soundness(
    tmp_path_factory: pytest.TempPathFactory,
    allowed: tuple[str, ...],
    data: st.DataObject,
) -> None:
    settings_dict = data.draw(_valid_toml_settings(allowed))
    toml_text = "".join(f"{key} = {_toml_literal(val)}\n" for key, val in settings_dict.items())
    path = tmp_path_factory.mktemp("cfg") / "settings.toml"
    path.write_text(toml_text)

    parsed = read_settings_file(path, allowed)
    assert set(parsed) <= set(allowed)
    config = ServerConfig(**parsed)
    assert isinstance(config, ServerConfig)


@given(
    bad_case=st.sampled_from(
        (
            ("read_budget_chars", True),
            ("read_budget_chars", False),
            ("read_budget_chars", 0),
            ("read_budget_chars", -10),
            ("read_budget_chars", 1.5),
            ("read_budget_chars", "100"),
            ("read_budget_window_seconds", True),
            ("read_budget_window_seconds", 0),
            ("read_budget_window_seconds", -5),
            ("backup_keep", True),
            ("backup_keep", 0),
            ("backup_keep", -3),
            ("backup_keep", 2.5),
            ("backup_keep", "3"),
            ("tool_timeout_seconds", True),
            ("tool_timeout_seconds", False),
            ("tool_timeout_seconds", 0),
            ("tool_timeout_seconds", 0.0),
            ("tool_timeout_seconds", -1.5),
            ("tool_timeout_seconds", float("nan")),
            ("tool_timeout_seconds", float("inf")),
            ("tool_timeout_seconds", float("-inf")),
            ("tool_timeout_seconds", "30"),
            ("importance_step", float("nan")),
            ("importance_step", float("inf")),
            ("importance_step", float("-inf")),
            ("importance_step", True),
            ("importance_step", "0.25"),
            ("viz_enabled", 1),
            ("viz_enabled", "true"),
            ("viz_port", False),
            ("viz_port", 8765.0),
            ("deferral_first_wait", 0),
            ("deferral_cap", 0),
            ("deferral_cap", MAX_DEFERRAL_CAP + 1),
            ("merge_undo_depth", 0),
            ("merge_cycle_limit", 0),
            ("approved_agents", [1, 2]),
            ("storage_backend", "invalid-backend"),
        )
    ),
)
def test_read_settings_file_strict_rejection(
    tmp_path_factory: pytest.TempPathFactory,
    bad_case: tuple[str, Any],
) -> None:
    key, value = bad_case
    path = tmp_path_factory.mktemp("bad") / "config.toml"
    path.write_text(f"{key} = {_toml_literal(value)}\n")

    with pytest.raises(ConfigFileError) as exc_info:
        read_settings_file(path, USER_FILE_SETTINGS)
    assert key in str(exc_info.value)


@given(
    secret=st.from_regex(r"s3cr3t_[a-zA-Z0-9]{8,16}", fullmatch=True),
    target=st.sampled_from(
        (
            *ENVIRONMENT_ONLY,
            "storage_backend",
            "backup_keep",
            "read_budget_chars",
            "tool_timeout_seconds",
            "viz_enabled",
            "not_a_real_setting",
        )
    ),
    allowed=st.sampled_from((PROJECT_FILE_SETTINGS, USER_FILE_SETTINGS)),
)
def test_config_file_error_never_leaks_secret_values(
    tmp_path_factory: pytest.TempPathFactory,
    secret: str,
    target: str,
    allowed: tuple[str, ...],
) -> None:
    path = tmp_path_factory.mktemp("leak") / "config.toml"
    path.write_text(f"{target} = {_toml_literal(secret)}\n")

    with pytest.raises(ConfigFileError) as exc_info:
        read_settings_file(path, allowed)
    assert secret not in str(exc_info.value)


@given(
    bad_timeout=st.one_of(
        st.just(0.0),
        st.just(-0.0),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
        st.floats(max_value=0.0, allow_nan=False, allow_infinity=False),
    )
)
def test_server_config_rejects_non_positive_or_non_finite_timeout(bad_timeout: float) -> None:
    with pytest.raises(ValidationError):
        ServerConfig(tool_timeout_seconds=bad_timeout)


@given(
    user_graph=_VALID_GRAPH_NAMES,
    project_graph=_VALID_GRAPH_NAMES,
    env_graph=_VALID_GRAPH_NAMES,
    set_user=st.booleans(),
    set_project=st.booleans(),
    set_env=st.booleans(),
)
@settings(max_examples=50, deadline=None)
def test_config_precedence_env_over_project_over_user_over_default(
    tmp_path_factory: pytest.TempPathFactory,
    user_graph: str,
    project_graph: str,
    env_graph: str,
    set_user: bool,
    set_project: bool,
    set_env: bool,
) -> None:
    root = tmp_path_factory.mktemp("prec")
    user_path = root / "user.toml"
    project_path = root / "project.toml"
    user_path.write_text(f'graph = "{user_graph}"\n' if set_user else "")
    project_path.write_text(f'graph = "{project_graph}"\n' if set_project else "")

    saved = {
        k: os.environ.get(k)
        for k in ("EPIMEMER_USER_CONFIG", "EPIMEMER_CONFIG", *ENV_VARIABLES.values())
    }
    try:
        for env_key in ENV_VARIABLES.values():
            os.environ.pop(env_key, None)
        os.environ["EPIMEMER_USER_CONFIG"] = str(user_path)
        os.environ["EPIMEMER_CONFIG"] = str(project_path)
        if set_env:
            os.environ["EPIMEMER_GRAPH"] = env_graph

        cfg = load_config()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    expected = (
        env_graph if set_env else project_graph if set_project else user_graph if set_user else ""
    )
    assert cfg.graph == expected


@given(
    graph=_VALID_GRAPH_NAMES,
    backend=st.sampled_from(("memory", "sqlite", "surrealdb", "postgres")),
    prefix=st.sampled_from(("/tmp/logs/", "~/logs/", "/var/log/epimemer/")),
)
def test_resolve_log_file_substitutes_valid_graph(graph: str, backend: str, prefix: str) -> None:
    cfg = ServerConfig(
        storage_backend=backend,
        graph=graph,
        log_file=f"{prefix}{{graph}}-{{graph}}.log",
    )
    resolved = resolve_log_file(cfg)
    assert resolved is not None
    assert "{graph}" not in resolved
    assert f"{graph}-{graph}.log" in resolved
    assert not resolved.startswith("~")


@given(
    bad_graph=_INVALID_GRAPH_NAMES,
    backend=st.sampled_from(("memory", "sqlite", "surrealdb")),
)
def test_resolve_log_file_leaves_invalid_graph_unreplaced(bad_graph: str, backend: str) -> None:
    try:
        validate_graph_name(bad_graph)
    except ValueError:
        pass
    else:
        assume(False)

    cfg = ServerConfig(storage_backend=backend, graph=bad_graph, log_file="/tmp/{graph}.log")
    assert opening_graph(cfg) == bad_graph
    assert resolve_log_file(cfg) == "/tmp/{graph}.log"


@given(
    dest=st.one_of(
        st.none(),
        st.just(""),
        st.sampled_from(("s3://bucket/prefix", "gs://bucket/prefix", "/var/backups/epimemer")),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-/", min_size=1, max_size=20).map(
            lambda tail: f"~/{tail}"
        ),
    )
)
def test_resolve_backup_destination(dest: str | None) -> None:
    cfg = ServerConfig(backup_destination=dest)
    resolved = resolve_backup_destination(cfg)
    if not dest:
        assert resolved is None
    elif dest.startswith(("s3://", "gs://")):
        assert resolved == dest
    elif dest.startswith("~"):
        assert resolved is not None
        assert not resolved.startswith("~")
        assert resolved == os.path.expanduser(dest)
    else:
        assert resolved == dest


# --- tools pure helpers properties ---


@given(
    chosen=st.lists(
        st.sampled_from(_VALID_REFLECT_ONLY),
        min_size=1,
        max_size=len(_VALID_REFLECT_ONLY) + 3,
    )
)
def test_reflect_selection_canonical_order_and_deduplication(chosen: list[str]) -> None:
    selected = reflect_selection(chosen)
    expected = [key for key in _CANONICAL_REFLECT_KEYS if key in chosen]
    assert selected == expected
    assert len(selected) == len(set(selected))
    assert "temporal_contradictions" not in selected


def test_reflect_selection_none_returns_all_canonical() -> None:
    assert reflect_selection(None) == list(_CANONICAL_REFLECT_KEYS)


@given(
    valid_prefix=st.lists(st.sampled_from(_VALID_REFLECT_ONLY), max_size=4),
    unknown=st.lists(
        st.from_regex(r"bogus_[a-z]{3,8}", fullmatch=True),
        min_size=1,
        max_size=3,
        unique=True,
    ),
)
def test_reflect_selection_rejects_unknown_and_empty(
    valid_prefix: list[str], unknown: list[str]
) -> None:
    with pytest.raises(ValueError, match="Empty selection"):
        reflect_selection([])

    with pytest.raises(ValueError) as exc_info:
        reflect_selection([*valid_prefix, *unknown])
    msg = str(exc_info.value)
    for bad in unknown:
        assert bad in msg


@given(
    missing=st.lists(
        st.sampled_from(_CANONICAL_REFLECT_KEYS),
        min_size=1,
        max_size=len(_CANONICAL_REFLECT_KEYS),
        unique=True,
    ),
    conditional=st.booleans(),
)
def test_stalled_reflect_advice_skips_first_and_dependents(
    missing: list[str], conditional: bool
) -> None:
    advice = _stalled_reflect_advice(missing, conditional=conditional)
    first = missing[0]
    assert f"`{first}`" in advice
    if conditional:
        assert advice.startswith("If the same lists")
    else:
        assert advice.startswith("Tell the user")

    expected_rest = [
        key for key in missing[1:] if not (first == "contradictions" and key == "recurrences")
    ]
    match = re.search(r"reflect\(only=(\[[^\]]*\])\)", advice)
    if expected_rest:
        assert match is not None
        suggested = json.loads(match.group(1))
        assert suggested == expected_rest
        assert first not in suggested
        if first == "contradictions":
            assert "recurrences" not in suggested
        # The suggested list must be accepted by reflect_selection.
        assert set(reflect_selection(suggested)) == set(suggested)
    else:
        assert match is None


@given(
    prior_outcome=st.sampled_from(("partial", "timed_out")),
    prior_missing=st.lists(
        st.sampled_from(_CANONICAL_REFLECT_KEYS),
        min_size=0,
        max_size=len(_CANONICAL_REFLECT_KEYS),
        unique=True,
    ),
    only=st.lists(
        st.sampled_from(_VALID_REFLECT_ONLY),
        min_size=1,
        max_size=len(_VALID_REFLECT_ONLY),
        unique=True,
    ),
    t0=datetimes_utc(),
    t1=datetimes_utc(),
)
def test_next_reflect_attempt_preserves_or_narrows_unresolved_prior(
    prior_outcome: str,
    prior_missing: list[str],
    only: list[str],
    t0: Any,
    t1: Any,
) -> None:
    prior = ReflectAttempt(outcome=prior_outcome, at=t0, not_reached=tuple(prior_missing))
    updated = next_reflect_attempt(prior, only=only, partial=False, not_reached=(), now=t1)
    completed = set(reflect_selection(only))

    if not prior_missing:
        assert updated == prior
    elif set(prior_missing) <= completed:
        assert updated.outcome == "completed"
        assert updated.not_reached == ()
    else:
        assert updated.outcome == prior_outcome
        assert updated.at == prior.at
        assert updated.not_reached == tuple(k for k in prior_missing if k not in completed)


@given(
    outcome=st.sampled_from(("completed", "partial", "timed_out")),
    not_reached=st.lists(
        st.sampled_from(_CANONICAL_REFLECT_KEYS),
        min_size=0,
        max_size=5,
        unique=True,
    ),
    at=datetimes_utc(),
    has_prior_warning=st.booleans(),
)
def test_with_reflect_warning_preserves_inputs_and_first_warning(
    outcome: str,
    not_reached: list[str],
    at: Any,
    has_prior_warning: bool,
) -> None:
    attempt = ReflectAttempt(outcome=outcome, at=at, not_reached=tuple(not_reached))
    base: dict[str, Any] = {"ok": True}
    if has_prior_warning:
        base["warnings"] = [{"kind": "earlier", "message": "First message"}]
        base["warning"] = "First message"
        base["notify_user"] = False
    snapshot = copy.deepcopy(base)

    assert with_reflect_warning(None, base) is base
    warned = with_reflect_warning(attempt, base)
    assert base == snapshot

    if outcome == "completed":
        assert warned is base
    else:
        assert warned["notify_user"] is True
        assert warned["warnings"][-1]["kind"] == f"reflect_{outcome}"
        assert warned["warning"] == warned["warnings"][0]["message"]
        if has_prior_warning:
            assert warned["warnings"][0] == {"kind": "earlier", "message": "First message"}
            assert len(warned["warnings"]) == 2
        else:
            assert len(warned["warnings"]) == 1


@given(
    node=epistemic_nodes(),
    extra_meta=metadata_dicts(max_size=4, max_leaves=8),
    has_merge_undo=st.booleans(),
    undo_payload=metadata_dicts(max_size=2, max_leaves=4),
)
def test_node_for_read_strips_merge_undo_without_mutation(
    node: Any,
    extra_meta: dict[str, Any],
    has_merge_undo: bool,
    undo_payload: dict[str, Any],
) -> None:
    meta = dict(extra_meta)
    meta.pop(MERGE_UNDO_KEY, None)
    clean_meta = copy.deepcopy(meta)
    if has_merge_undo:
        meta[MERGE_UNDO_KEY] = undo_payload

    node_with_meta = node.model_copy(update={"metadata": meta})
    meta_snapshot = copy.deepcopy(node_with_meta.metadata)

    rendered = _node_for_read(node_with_meta)

    assert node_with_meta.metadata == meta_snapshot
    assert MERGE_UNDO_KEY not in rendered["metadata"]

    node_without_undo = node.model_copy(update={"metadata": clean_meta})
    assert rendered == _node_to_dict(node_without_undo)
