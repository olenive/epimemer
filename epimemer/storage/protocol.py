"""Storage backend protocol.

Defines the interface that every storage backend implements in full: the
in-memory store, SurrealDB, SQLite and Postgres.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol, TypeVar

from pydantic import BaseModel, Field, PlainSerializer, field_validator

from epimemer.core.advisories import (
    AdvisoryAction,
    AdvisoryKind,
    WarningPolicy,
    resolved_action,
)
from epimemer.core.seat import JudgeConfirmation
from epimemer.core.types import (
    Agent,
    DecisionKind,
    DecisionRecord,
    EdgeType,
    EmbeddingRecord,
    EpistemicNode,
    JudgeRef,
    JudgeUsage,
    Metacontext,
    NodeEdge,
    NodeStatus,
    NodeType,
    RawDocument,
    RelationLabel,
    RelationVerdict,
    Segment,
    Timeline,
    agent_aliases,
    resolve_agent,
)
from epimemer.storage.active_graph import GraphGuard
from epimemer.storage.timestamps import iso_micros

_M = TypeVar("_M", bound=BaseModel)

GRAPH_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Which endpoint of an edge a lookup matches on — the src (`"from"`, outgoing)
# or the dst (`"to"`, incoming). Named rather than boolean because a caller
# reading `direction="to"` needs no comment and `incoming=True` does.
EdgeDirection = Literal["from", "to"]


# Signed 64-bit integer ceiling, matching SurrealDB's integer storage, SQLite's
# INTEGER, and Postgres's bigint. Counters are non-negative counts bounded here.
MAX_COUNTER = 2**63 - 1


def validate_counter(value: int, *, name: str = "counter") -> int:
    """Reject non-integer, negative, or wider-than-64-bit counter values.

    Every backend applies this to `set_reflect_counter`, `set_reflect_round`,
    and `set_backup_counter` so all four agree on the legal domain (0 to
    `MAX_COUNTER`) rather than wrapping on SurrealDB or overflowing on SQLite
    and Postgres.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Invalid {name} {value!r}: must be an integer.")
    if value < 0 or value > MAX_COUNTER:
        raise ValueError(f"Invalid {name} {value}: must be between 0 and {MAX_COUNTER}.")
    return value


def validate_graph_name(name: str) -> str:
    """Reject graph names that are not a plain identifier. Returns the name.

    Graph names arrive from agent-facing MCP tools as arbitrary strings and
    reach SurrealQL that cannot fully parameterize a database name, so a name
    containing a backtick can close the quoting and append its own statements.
    Every backend applies this so the two agree on what a legal graph name is —
    a name one backend accepts must never be one the other would interpolate.
    """
    if not isinstance(name, str) or not GRAPH_NAME_PATTERN.fullmatch(name):
        raise ValueError(
            f"Invalid graph name {name!r}. Graph names must be 1-64 characters "
            "of letters, digits, hyphen or underscore."
        )
    return name


def resolve_reflect_threshold(override: int | None, default: int) -> int:
    """The one rule for which reflect threshold wins: a graph's override, else
    the process default.

    Trivial, and deliberately shared rather than inlined. It lives beside the
    protocol methods that store the override because both the MCP tools and the
    visualization instrumentation resolve it, and a second copy is how a badge
    starts showing a number the ingest path does not judge against.
    """
    return default if override is None else override


def resolve_backup_threshold(override: int | None, default: int) -> int:
    """The one rule for which backup threshold wins: a graph's override, else
    the process default.

    `resolve_reflect_threshold` said twice, deliberately rather than shared: the
    two thresholds are stored apart, mean different things, and a single
    function taking both would be one place that had to remember which number it
    was resolving. Trivial and separate beats clever and shared.
    """
    return default if override is None else override


def resolve_require_judge(override: bool | None, default: bool) -> bool:
    """Whether this graph refuses a write that names no judge.

    A graph's own answer wins; `None` means *follow the process default*, and
    deliberately not the default's current **value** — so changing the
    configured default later still reaches a graph that was once set and then
    cleared. The same rule `resolve_reflect_threshold` states, for the same
    reason.
    """
    return default if override is None else override


# How far back along a `merged_into` chain the partitions are retained. Ten
# levels of one lineage stay reversible; the eleventh and beyond become
# permanent. Not aimed at storage: a merge retires its sources rather than
# deleting them, so what it already keeps and never reclaims (~3.4 KB of husk
# and vector) dwarfs the payload it adds (~190 B). It bounds the one claim that
# keeps absorbing restatements, whose history otherwise grows without limit.
DEFAULT_MERGE_UNDO_DEPTH = 10

# How many completed merge/reverse cycles a fact may have behind it before the
# next merge refuses. One is an ordinary correction; two can be two judges
# disagreeing; the third attempt is an oscillation nobody wants, and an agent
# can run it indefinitely without noticing.
DEFAULT_MERGE_CYCLE_LIMIT = 2


class MergeOverrides(BaseModel):
    """A graph's own answers about merging, where it has any.

    `None` on a field means *follow the process default* — deliberately not the
    default's current value, so that changing a default later still reaches a
    graph that was once overridden and then cleared. Same rule as the reflect
    threshold, and stated again rather than shared because the two are stored
    apart and a reader of one should not have to find the other.
    """

    undo_depth: int | None = None
    cycle_limit: int | None = None


class MergeSettings(BaseModel):
    """The numbers actually in force for a merge on this graph.

    Built with no arguments it carries the built-in defaults, which is what a
    caller with no `ServerConfig` in reach falls back to; the server passes the
    process defaults from its config instead.
    """

    undo_depth: int = DEFAULT_MERGE_UNDO_DEPTH
    cycle_limit: int = DEFAULT_MERGE_CYCLE_LIMIT


def resolve_merge_settings(
    overrides: MergeOverrides | None, defaults: MergeSettings
) -> MergeSettings:
    """The merge numbers in force: the graph's overrides, else the process
    defaults.

    Shared for the reason `resolve_reflect_threshold` is shared: the tools, the
    merge path and anything reporting the settings all resolve them, and a
    second copy is how a reported number drifts from the one the gate applies.
    """
    if overrides is None:
        return defaults
    return MergeSettings(
        **defaults.model_dump()
        | {field: value for field, value in overrides.model_dump().items() if value is not None}
    )


# How many reflect rounds a `never_retrieved` nominee waits after its first
# deferral, and the longest any later wait may grow to. Each further deferral
# doubles the wait up to the cap: with these, the first deferral waits 2
# rounds, the second 4, and the fifth and every one after it 32.
DEFAULT_DEFERRAL_FIRST_WAIT = 2
DEFAULT_DEFERRAL_CAP = 32


# The longest a cap may be set to, in reflect rounds. Eventual review is what a
# deferral promises, so the cap must not be settable to a value that amounts to
# never, and an agent must not be able to hide its own nominees indefinitely by
# raising it. 1024 rounds is already far longer than any graph is likely to
# run between looks; the bound only stops the number meaning *for ever*.
#
# Enforced where a value is written (`configure_deferral`, config load) and
# applied where one is read (`resolve_deferral_settings` clamps to it), never
# as a bound on the models: a model bound fires on every read, so a value
# stored before the ceiling existed would fail every reflect, export and
# import of its graph, and could not even be read to be cleared.
MAX_DEFERRAL_CAP = 1024


class ReflectAttempt(BaseModel, frozen=True):
    """The latest reflect outcome on this server, kept out of graph bundles."""

    outcome: Literal["completed", "partial", "timed_out"]
    at: Annotated[datetime, PlainSerializer(iso_micros, when_used="json")]
    not_reached: tuple[str, ...] = ()

    @field_validator("at")
    @classmethod
    def _as_utc(cls, at: datetime) -> datetime:
        # Match the persisted timestamp even in memory, where no JSON round trip occurs.
        if at.tzinfo is None:
            return at.replace(tzinfo=UTC)
        try:
            return at.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError(
                f"Timestamp {at.isoformat()} overflows the UTC datetime range."
            ) from exc


def completed_reflect_attempt() -> ReflectAttempt:
    return ReflectAttempt(outcome="completed", at=datetime.now(UTC))


class ReflectCompletion(BaseModel):
    """What closing a reflect did: the stores it cleared and the round it left."""

    stores_cleared: int
    reflect_round: int


class DeferralOverrides(BaseModel):
    """A graph's own answers about deferral, where it has any.

    `None` on a field means *follow the process default*, deliberately not the
    default's current value, so changing a default later still reaches a graph
    that was once overridden and then cleared. Same rule as `MergeOverrides`.
    """

    first_wait: int | None = Field(default=None, ge=1)
    cap: int | None = Field(default=None, ge=1)


class DeferralSettings(BaseModel):
    """The deferral numbers in force on this graph, in reflect rounds.

    No rule tying `cap` to `first_wait` here, on purpose: the two can come from
    different places (an override and a later process default), and a reflect
    that refused to run because they disagreed would be worse than the wait
    rule's own answer, which caps at `cap` either way. `configure_deferral`
    refuses the disagreement where an agent can be told about it.
    """

    first_wait: int = Field(default=DEFAULT_DEFERRAL_FIRST_WAIT, ge=1)
    cap: int = Field(default=DEFAULT_DEFERRAL_CAP, ge=1)


def resolve_deferral_settings(
    overrides: DeferralOverrides | None, defaults: DeferralSettings
) -> DeferralSettings:
    """The deferral numbers in force: the graph's overrides, else the process
    defaults, each clamped to `MAX_DEFERRAL_CAP`.

    Pure and shared for the reason `resolve_merge_settings` is: the nominator,
    `apply_reflection` and `configure_deferral` all resolve them, and a second
    copy is how a reported wait drifts from the one the nominator applies.

    The clamp is how the ceiling reaches a value written before it existed, or
    carried in by a bundle: such a value is read as it is stored and behaves as
    the ceiling, so the graph keeps working and the promise of eventual review
    still holds.
    """
    first_wait = defaults.first_wait
    cap = defaults.cap
    if overrides is not None:
        first_wait = first_wait if overrides.first_wait is None else overrides.first_wait
        cap = cap if overrides.cap is None else overrides.cap
    return DeferralSettings(
        first_wait=min(first_wait, MAX_DEFERRAL_CAP), cap=min(cap, MAX_DEFERRAL_CAP)
    )


def clamped_deferral_overrides(overrides: DeferralOverrides) -> dict[str, int]:
    """The stored overrides above `MAX_DEFERRAL_CAP`, by name, as stored.

    Empty for any value `configure_deferral` could have written; a value here
    came from before the ceiling existed or from a bundle, and resolves to the
    ceiling.
    """
    return {
        name: value
        for name, value in overrides.model_dump().items()
        if value is not None and value > MAX_DEFERRAL_CAP
    }


class WarningOverrides(BaseModel):
    """A graph's own answers about advisories, where it has any.

    `None` on a scalar means *follow the process default* — deliberately not the
    default's current value, so changing a default later still reaches a graph
    that was once overridden and then cleared. Same rule as `MergeOverrides`.

    `by_kind` is the one field that does not work that way, because it is a map
    rather than a scalar. An empty map means *nothing overridden per kind*, and
    the entries it does carry are **merged over** the default's rather than
    replacing them: a graph that has an opinion about one kind has not thereby
    withdrawn the defaults for the others, and a map override that silently
    drops unnamed keys is the same class of bug as a field-by-field rebuild
    forgetting a field.
    """

    surface: bool | None = None
    default_action: AdvisoryAction | None = None
    by_kind: dict[AdvisoryKind, AdvisoryAction] = Field(default_factory=dict)


def resolve_warning_policy(
    overrides: WarningOverrides | None, default: WarningPolicy
) -> WarningPolicy:
    """The advisory policy in force here: the graph's answers over the process default.

    Pure, and the only place the fallback lives — the tools that raise an
    advisory and the tool that reports the settings both resolve through this,
    and a second copy is how a reported policy drifts from the one applied.
    """
    if overrides is None:
        return default.model_copy(deep=True)
    return WarningPolicy(
        surface=default.surface if overrides.surface is None else overrides.surface,
        default_action=(
            default.default_action if overrides.default_action is None else overrides.default_action
        ),
        by_kind={**default.by_kind, **overrides.by_kind},
    )


def warning_settings(graph: str, overrides: WarningOverrides, default: WarningPolicy) -> dict:
    """What is in force about advisories on `graph`, and what this graph chose.

    Pure, and the single shape for the answer: `configure_warnings` returns it
    to the agent and the dashboard's read-only panel asks for the same thing
    over the visualization hub. Two renderings of one policy is how a panel
    comes to disagree with the tool about what a graph is set to.

    `overridden` is what makes *inherited* a state the reader can see. A kind
    set explicitly to the value it would have inherited anyway is not the same
    as one following the default: the first stays put when the default changes,
    the second tracks it.
    """
    policy = resolve_warning_policy(overrides, default)
    kinds = sorted(kind.value for kind in AdvisoryKind)
    return {
        "graph": graph,
        "surface": policy.surface,
        "actions": {kind: resolved_action(policy, AdvisoryKind(kind)).value for kind in kinds},
        "overridden": {
            key: value
            for key, value in overrides.model_dump(mode="json", exclude_none=True).items()
            if value != {}
        },
    }


def drop_none_values(value):
    """Remove None-valued keys from dicts, recursively. Returns a new value.

    Python has one "nothing" (``None``); SurrealDB has two — ``NULL`` (the key
    exists, its value is nothing) and ``NONE`` (the key does not exist). They do
    not compare equal, and the Python driver has no way to express ``NULL`` for
    a parameterized value: every ``None`` is encoded as ``NONE``, so the key is
    simply absent from the stored row.

    Rather than let that produce different behaviour per backend, every backend
    normalizes the same way *before* writing: a None-valued key is dropped, so
    absence is the single representation of "no information". In a free-form
    bag like `metadata`, `{"note": None}` and `{}` mean the same thing, so
    nothing recoverable is lost.

    Note the asymmetry, which mirrors SurrealDB exactly: a None *inside a list*
    is preserved, because arrays keep their positions and dropping an element
    would shift every index after it.

    Declared model fields are unaffected in practice — they are absent from the
    stored row either way, and Pydantic refills their `= None` default on read.

    A model met on the way down, a list of timepoints inside a timeline for
    instance, is cleaned by `normalize_for_storage`, so the rule reaches a dict
    at any depth of a record, as it does in SurrealDB.
    """
    if isinstance(value, BaseModel):
        return normalize_for_storage(value)
    if isinstance(value, dict):
        return {k: drop_none_values(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_none_values(v) for v in value]
    return value


class TimelineConflict(Exception):
    """A timeline write carried a version the store no longer holds.

    A timeline is one record rewritten whole, so without this a caller that read
    it, changed it and wrote it back would overwrite whatever another writer
    stored in between: an ordering constraint, a verdict, a recurrence rule. The
    write is refused instead, and nothing it would have written lands. Every
    backend raises this and only this when the check fails, so a caller catches
    one thing whichever backend it runs on.

    `expected` is the version the write carried, the one its timeline was read
    at. `found` is what the store holds, or None when there is no record under
    the id.
    """

    def __init__(self, timeline_id: str, expected: int, found: int | None) -> None:
        self.timeline_id = timeline_id
        self.expected = expected
        self.found = found
        held = "no record of it" if found is None else f"version {found}"
        super().__init__(
            f"timeline {timeline_id} was read at version {expected}, and the store now holds {held}"
        )


class SchemaTooNew(Exception):
    """A graph written by a newer Epimemer than this one, refused rather than opened.

    Each persistent backend stamps a graph with the schema version it wrote,
    and steps an older graph up to its own version on open. A graph stamped
    with a higher number than this code knows has tables, rows or meanings this
    code cannot read correctly, and writing into it would damage what the newer
    version wrote. So the open is refused before anything is written, and the
    remedy is to upgrade Epimemer. Every backend raises this and only this for
    it, so the server and the CLI report it the same way whichever is
    configured.

    `stored` is the version the graph carries, `supported` the highest this
    code can open.
    """

    def __init__(self, graph: str, stored: int, supported: int) -> None:
        self.graph = graph
        self.stored = stored
        self.supported = supported
        super().__init__(
            f"graph '{graph}' is at schema version {stored}, and this Epimemer opens "
            f"versions up to {supported}: a newer Epimemer wrote it. Upgrade Epimemer to "
            "open this graph. Nothing in it was changed."
        )


def next_timeline_version(timeline: Timeline, found: int | None) -> int:
    """The version a write of `timeline` stores, given the version the store holds.

    The rule every backend applies on every timeline write except a verbatim
    restore: the write lands only when the store holds the version the timeline
    was read at, and stores one more. No record counts as version 0, which is
    what a timeline never stored carries. Anything else raises
    `TimelineConflict`.
    """
    if (0 if found is None else found) != timeline.version:
        raise TimelineConflict(timeline.id, timeline.version, found)
    return timeline.version + 1


def normalize_for_storage[M: BaseModel](model: _M) -> _M:
    """Return a copy of `model` with None-valued dict keys dropped at every depth.

    Every backend applies this on the way in, so a record round-trips
    identically whichever backend is configured. The walk goes through nested
    models as well as dicts and lists, so a timepoint's `metadata` inside a
    timeline is cleaned exactly as the timeline's own is: SurrealDB drops a
    None-valued key wherever it sits, and the others must store the same thing.
    See `drop_none_values`.
    """
    updates = {
        name: drop_none_values(attr)
        for name in type(model).model_fields
        if isinstance(attr := getattr(model, name, None), BaseModel | dict | list)
    }
    return model.model_copy(update=updates) if updates else model


class PassagesCited(Exception):
    """A re-cut refused because nodes already cite the passages it would replace.

    Raised by `resegment_tx` from inside its transaction, so nothing has
    changed when it arrives. `citing` counts the nodes, at any status, whose
    `source_id` is one of the document's passages: once a claim cites a passage
    the passage is provenance, and the document is ingested again rather than
    re-cut.
    """

    def __init__(self, *, document_id: str, citing: int) -> None:
        self.document_id = document_id
        self.citing = citing
        super().__init__(
            f"{citing} node{'' if citing == 1 else 's'} already cite the passages of "
            f"document {document_id}, so its cut can no longer be replaced"
        )


def require_own_passages(document_id: str, segments: Sequence[Segment]) -> None:
    """Refuse a re-cut whose passages name another document or repeat an id.

    Every backend calls this before it reads anything, so a caller error is
    the same `ValueError` everywhere rather than a passage filed under the
    wrong document on one backend and a constraint failure on another.
    """
    foreign = sorted({s.source_id for s in segments if s.source_id != document_id})
    if foreign:
        raise ValueError(
            f"a re-cut of document {document_id} was given passages of {', '.join(foreign)}"
        )
    if len({s.id for s in segments}) != len(segments):
        raise ValueError(f"a re-cut of document {document_id} repeats a passage id")


class StorageBackend(Protocol):
    """Protocol for all storage backends.

    **`store_*` is upsert by id.** Storing a record whose id already exists
    replaces it in place; it must not duplicate the record and must not
    silently do nothing. Every caller relies on this — `_record_retrieval`
    re-stores each node a search returned, `add_timeline_timepoint` re-stores
    the timeline — so a backend that treats `store_*` as insert-only loses those
    writes without raising. `write_batch_tx` is the deliberate exception; see
    its docstring. A timeline's replacement is also conditional on its
    `version`; see `store_timeline`.

    **Records round-trip unchanged.** What `store_*` accepts is what the
    matching getter returns: content is preserved byte-for-byte (unicode,
    quotes, backticks, `$`, newlines — a backend that reaches its store through
    query text must parameterize rather than interpolate), floats keep their
    precision, and nested structure is preserved.

    **The one documented exception is None-valued dict keys**, which every
    backend drops on the way in, at any depth of the record, by calling
    `normalize_for_storage`. Callers must treat absence as the only
    representation of "no information" in free-form dicts like `metadata`;
    `{"note": None}` is stored, and reads back, as `{}`.
    A new backend that skips this normalization will *appear* to work — it will
    simply be more faithful than the others — and will diverge the moment a
    caller writes a None. Apply it.

    Backend parity is covered by `tests/storage/test_storage_parity.py`, which
    runs the same assertions against every implementation. A new backend should
    be added to the fixture there and in `tests/conftest.py`; if it passes both,
    it satisfies this contract.
    """

    # --- Lifecycle ---

    async def connect(self) -> None:
        """Open any underlying connection. Called once at startup.

        A backend with nothing to open (e.g. in-memory) implements this as a
        no-op so callers can invoke it unconditionally.
        """
        ...

    async def close(self) -> None:
        """Release any underlying connection. Called once at shutdown.

        A no-op for backends holding no external resources.
        """
        ...

    # --- Documents ---

    async def store_document(self, doc: RawDocument) -> str:
        """Store a raw document. Returns the document id."""
        ...

    async def get_document(self, doc_id: str) -> RawDocument | None:
        """Retrieve a document by id."""
        ...

    async def get_document_by_source(self, source: str) -> RawDocument | None:
        """First document whose `source` name matches — lets find_nodes resolve a
        source by its human name (e.g. "ISSUES.md"), not just its id."""
        ...

    async def query_documents(self) -> Sequence[RawDocument]:
        """Every document in the active graph. Unordered.

        Whole-table, and the only read that reaches a document without already
        knowing its id or its source name. Export is what needs it: a bundle
        that carried the nodes but not the text they were extracted from would
        restore a graph whose provenance edges point at nothing.
        """
        ...

    # --- Segments ---

    async def store_segment(self, segment: Segment) -> str:
        """Store a segment. Returns the segment id."""
        ...

    async def get_segments_for_document(self, doc_id: str) -> Sequence[Segment]:
        """Retrieve all segments for a document."""
        ...

    async def get_segments(self, segment_ids: Sequence[str]) -> dict[str, Segment]:
        """`get_segments_for_document` by id instead of by document, batched.

        A lexical search over the segment corpus comes back with ids and scores;
        rendering those hits needs their text and their document. Nothing else
        in the protocol could fetch a segment by its own id — the only route was
        through the document that contains it, which a hit does not know.

        **Ids that are not segments are absent from the map**, rather than
        present with a `None` value, so `result.get(sid)` behaves exactly like a
        single-segment lookup would. This follows `get_nodes` rather than
        `get_edges_for`: a list has an empty value and a segment does not.
        Repeated ids collapse; an empty request returns `{}` without touching
        the store.
        """
        ...

    async def query_segments(self) -> Sequence[Segment]:
        """Every segment in the active graph. Unordered.

        The counterpart to `query_documents`, and separate from
        `get_segments_for_document` for the reason `get_segments` is: a segment
        whose document has gone is still a segment, and an export that walked
        the documents would silently leave it out.
        """
        ...

    # --- Epistemic Nodes ---

    async def store_node(self, node: EpistemicNode) -> str:
        """Store an epistemic node (Topic, Fact, or Inference). Returns the node id."""
        ...

    async def get_node(self, node_id: str) -> EpistemicNode | None:
        """Retrieve a node by id."""
        ...

    async def query_nodes(
        self,
        *,
        node_type: NodeType | None = None,
        status: NodeStatus = NodeStatus.ACTIVE,
        at_time: datetime | None = None,
    ) -> Sequence[EpistemicNode]:
        """Query nodes by type, status, and/or temporal filter."""
        ...

    async def get_nodes(self, node_ids: Sequence[str]) -> dict[str, EpistemicNode]:
        """`get_node` for many ids in a bounded number of statements.

        A batching of *cost*, not of *answer*: each id maps to exactly what
        `get_node` would return for it, at any status.

        **Ids that are not nodes are absent from the map**, rather than present
        with a `None` value — so `result.get(node_id)` behaves exactly like
        `await get_node(node_id)` and callers keep the check they already write.
        This differs from `get_edges_for`, where every id gets a key: a list has
        an empty value and a node does not. Repeated ids collapse; an empty
        request returns `{}` without touching the store.

        Backends must not answer this with one statement per id — that is the
        cost it exists to remove. On SurrealDB a node's table is not known from
        its id, so the single-node form probes topic, then fact, then inference:
        1–3 round-trips each, and 2,104 of them in one `reflect` at 1,200 nodes.
        """
        ...

    async def get_node_by_content(
        self,
        content: str,
        *,
        node_type: NodeType | None = None,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> EpistemicNode | None:
        """First node with exactly this content — for exact-name upsert of
        source/tag entity nodes (so a repeated name reuses one node)."""
        ...

    async def query_changes(
        self,
        *,
        start: datetime,
        end: datetime,
        node_type: NodeType | None = None,
    ) -> Sequence[EpistemicNode]:
        """Nodes whose creation or retirement falls in the half-open window
        [start, end).

        A node matches if its `created_at` is in the window (born), its
        `superseded_at` is in the window (retired — covers both supersession and
        merge), or **any of its lifecycle episodes** began or ended there.

        The episodes are why the last clause exists: a node that retired,
        returned and retired again has one `superseded_at`, and a window over
        the first retirement would otherwise not match it at all. Returns plain
        nodes regardless of status; callers derive the specific lifecycle events
        from each node's episodes and timestamps.
        """
        ...

    async def get_relation_kind(self, label: str) -> str | None:
        """The kind of any existing user-tier edge with this label, or None.
        Lets a coined label reuse its kind (classified once per label)."""
        ...

    async def count_nodes_by_type(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> dict[NodeType, int]:
        """Count nodes grouped by type, filtered by status.

        Backends should implement this as an aggregate query rather than
        materializing nodes, so it stays cheap on large graphs.
        """
        ...

    async def count_nodes_without_metacontext(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> int:
        """How many nodes carry no `has_metacontext` edge at all.

        **The migration's completeness check.** A metacontext is required at
        ingest and absence means nothing, so a node with no metacontext is a node
        nothing will ever compare, merge or return from a scoped search,
        reachable only by a graph written before the requirement. Zero here is
        the answer, and `epimemer metacontexts declare` is how a graph gets
        there.

        Ids rather than bodies, but not a single aggregate: the answer is a set
        difference, and a correlated subquery per node would cost more than the
        one id list this needs. Bounded by graph size, and read from
        `graph_stats`, which nothing calls in a loop.
        """
        ...

    # --- Edges ---

    async def store_edge(self, edge: NodeEdge) -> str:
        """Store an edge. Returns the edge id."""
        ...

    async def delete_edge(self, edge_id: str) -> None:
        """Delete an edge by id. A no-op if the edge does not exist."""
        ...

    async def get_edges_from(
        self, node_id: str, *, edge_type: EdgeType | None = None
    ) -> Sequence[NodeEdge]:
        """Get outgoing edges from a node, optionally filtered by type."""
        ...

    async def get_edges_to(
        self, node_id: str, *, edge_type: EdgeType | None = None
    ) -> Sequence[NodeEdge]:
        """Get incoming edges to a node, optionally filtered by type."""
        ...

    async def get_edges_for(
        self,
        node_ids: Sequence[str],
        *,
        direction: EdgeDirection,
        edge_type: EdgeType | None = None,
    ) -> dict[str, list[NodeEdge]]:
        """`get_edges_from`/`get_edges_to` for many nodes in one round-trip.

        Returns `{node_id: edges}` with the same edges the single-node method
        would return for each id, so this is a batching of *cost*, not a change
        of *answer*. Reflection reads the edges of every active node several
        times over; asking once per node is what makes `reflect` round-trip
        bound on a networked backend.

        **Every requested id is a key**, mapping to `[]` when it has no matching
        edges — including ids that are not nodes at all. Callers iterate the map
        and a missing key would silently skip a node, so absence has to mean
        "you did not ask" rather than "there were none". Repeated ids collapse to
        one entry; an empty request returns `{}` without touching the store.

        A self-loop belongs to its node in both directions, exactly as the
        single-node methods report it.

        Backends must answer this in a bounded number of statements —
        chunking a large id list is fine, one query per id is the thing this
        exists to replace — and must return whole edges, since callers read
        `label`, `kind`, `weight` and `metadata` off them.
        """
        ...

    async def count_edges_by_type(self) -> dict[EdgeType, int]:
        """Count edges grouped by edge type.

        Backends should implement this as an aggregate query rather than
        materializing edges, so it stays cheap on large graphs.
        """
        ...

    async def query_edges(self) -> Sequence[NodeEdge]:
        """Every edge in the active graph. Unordered.

        The active-graph counterpart to `viz_list_edges`, which names a database
        and is a dashboard read. Export needs the whole set and cannot get it
        from the endpoint lookups: an edge whose src is a document rather than a
        node would be reachable from neither end of a walk over the node ids.
        """
        ...

    # --- Atomic compound operations ---
    #
    # Every method here takes `judge: JudgeRef | None` and records it on the
    # lifecycle episode it writes — these are the calls that retire or return a
    # node, and *who decided that* belongs beside *when* (REVIEW_MODE.md §3).
    # The episode is built inside the backend, from the stored history, so
    # the judge has to arrive as an argument rather than on the node objects.
    #
    # `None` means **unknown**, and nothing more (§3.3). Whether a graph accepts
    # an unknown judge is a per-graph policy, checked once at the MCP boundary;
    # a backend never refuses on this account, because a backend that held the
    # policy would be a second place for it to differ.
    #
    # Supersession and merge each perform several writes (status change, node +
    # embedding store, edge migration, lineage edge). They are exposed as single
    # protocol methods so each backend can make them atomic — all-or-nothing —
    # rather than leaving a half-applied graph if a step fails midway.

    async def supersede_node_tx(
        self,
        old_node: EpistemicNode,
        new_node: EpistemicNode,
        new_embedding: EmbeddingRecord,
        lineage_edge: NodeEdge,
        *,
        status: NodeStatus,
        superseded_at: datetime,
        evidence_edges: Sequence[NodeEdge] = (),
        clear_edge_ids: Sequence[str] = (),
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically supersede ``old_node`` with ``new_node``.

        ``status`` says *why* — `CORRECTED` or `HISTORICAL`. It is passed
        in rather than assumed because the two are opposite events and only the
        caller knows which happened.

        Marks the old node with ``status`` and appends a lifecycle episode
        naming ``new_node`` as the counterpart ("superseded by whom" must
        be readable without joining on the lineage edge), stores and embeds the
        new node, migrates the old node's edges onto the new node per
        ``migration_disposition`` (history, review and judgment edges stay
        behind — a judgment was made against a wording),
        and persists ``lineage_edge`` (the superseded_by edge). Also inserts
        ``evidence_edges``
        (e.g. evidence_superseded flags on dependent inferences) and deletes
        ``clear_edge_ids`` (e.g. resolved supersession_candidate edges). If any
        step fails, the whole operation is rolled back.
        """
        ...

    async def supersede_by_existing_tx(
        self,
        old_node: EpistemicNode,
        existing_id: str,
        lineage_edge: NodeEdge,
        *,
        status: NodeStatus,
        superseded_at: datetime,
        evidence_edges: Sequence[NodeEdge] = (),
        clear_edge_ids: Sequence[str] = (),
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically supersede ``old_node`` by an already-existing node.

        Marks the old node with ``status`` (see ``supersede_node_tx``), appends
        a lifecycle episode with ``existing_id`` as the counterpart, and
        persists ``lineage_edge`` (superseded_by, old → existing). Unlike
        ``supersede_node_tx`` it does **not** create a new node, embed, or
        migrate edges — the existing node carries its own evidence. Inserts
        ``evidence_edges`` and deletes ``clear_edge_ids`` as above.
        All-or-nothing.
        """
        ...

    async def set_node_status_tx(
        self,
        nodes: Sequence[EpistemicNode],
        *,
        status: NodeStatus,
        at: datetime,
        edges: Sequence[NodeEdge] = (),
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically move every node in ``nodes`` to ``status``, as of ``at``.

        No node or embedding is created or destroyed, and ``edges`` is the one
        exception on the edge side: edges given here are written in the same
        transaction as the flip. Reactivating a claim needs it. A node put back
        to ACTIVE with no edge recording *why* is an assertion the graph makes
        and cannot attribute, and two transactions can leave exactly that state
        behind. Omitted — which is every other caller — this creates
        nothing, and archival's guarantee is unchanged.

        ``status`` says which direction this is and ``at`` is the instant it
        happened:

        - **A retirement** (any status but ACTIVE) sets ``superseded_at`` to
          ``at`` and appends a lifecycle episode with no counterpart, since
          nothing superseded the node — archival retires it for triviality.
        - **A return** (ACTIVE) clears ``superseded_at`` and closes the open
          episode at ``at``. A node with no open episode keeps an empty
          history rather than gaining an invented one.

        The instant is the caller's either way. A backend that reached for its
        own clock on the return would make the two halves of one round trip
        disagree about when it happened.

        Archival is the reason this exists: the caller exports the nodes first,
        and the flip must not apply partially, because a half-flipped batch
        makes the report of what was archived untrue. Restoring runs the same
        operation in the other direction.

        Raises if any node is missing, before flipping any of them.
        """
        ...

    async def merge_nodes_tx(
        self,
        source_nodes: Sequence[EpistemicNode],
        merged_node: EpistemicNode,
        merged_embedding: EmbeddingRecord,
        lineage_edges: Sequence[NodeEdge],
        *,
        merged_at: datetime,
        evidence_edges: Sequence[NodeEdge] = (),
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically merge ``source_nodes`` into ``merged_node``.

        Stores and embeds the merged node, migrates the sources' edges onto it
        per ``migration_disposition`` — history, review and judgment edges stay
        on the source, the last because the survivor's content is *synthesised*
        and so is not the wording anything was judged against — dropping
        self-loops where two merged sources were connected, and collapsing
        duplicate edges to one per src/dst/type,
        marks each source merged — appending a lifecycle episode naming
        ``merged_node`` as the counterpart, so the history says where the
        content went rather than only that the node left — and persists
        ``lineage_edges`` (the merged_into edges). If any step fails, the whole
        operation is rolled back.

        ``evidence_edges`` are the review flags on dependent inferences
        (``evidence_merged``), inserted inside the same transaction. They
        are anchored to the sources rather than the survivor, so they must be
        written *after* migration — a flag re-pointed onto the survivor would
        say a fact absorbed itself.
        """
        ...

    async def reverse_merge_tx(
        self,
        survivor: EpistemicNode,
        source_nodes: Sequence[EpistemicNode],
        restored_edges: Sequence[NodeEdge],
        *,
        restored_at: datetime,
        delete_edge_ids: Sequence[str],
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically undo one merge: put the sources back and destroy `survivor`.

        **This is the only hard delete in the system, and the only place a node
        is ever destroyed rather than retired.** Retirement is how things leave
        the active set and archival is an export; a merge survivor is the single
        exception, because its content was written by an agent, sourced from no
        document, and every claim it carried is restored to the sources it came
        from (REVIEW_MODE.md §7.7). **Never expose a general node delete through
        an MCP tool.** A system whose central rule is *nothing is destroyed*
        must not quietly acquire *delete anything* — and the next person wanting
        a hard delete will find whatever is built here and use it.

        Deleting the survivor also deletes its `EmbeddingRecord`s: the vector is
        stored per item, so removing the node alone strands an entry the index
        still returns. The cascade belongs here rather than to the caller.

        `restored_edges` are replayed exactly as they stood before the merge,
        including any that were between two merging sources and so were dropped
        outright as self-loops. `delete_edge_ids` names the edges the merge left
        behind — those it moved onto the survivor, its `merged_into` lineage,
        and the `evidence_merged` flags it wrote. Both are planned by
        `reverse_merge`, which also runs the guard deciding whether a reversal
        is permitted at all; a backend applies the plan and does not second-
        guess it. If any step fails, the whole operation is rolled back.

        Implementations must refuse rather than proceed if `survivor` still has
        edges after `delete_edge_ids` is applied. Reaching that state means the
        guard let something through, and a silent drop would destroy exactly
        what the guard exists to protect.
        """
        ...

    async def write_batch_tx(
        self,
        *,
        nodes: Sequence[EpistemicNode] = (),
        edges: Sequence[NodeEdge] = (),
        embeddings: Sequence[EmbeddingRecord] = (),
        timelines: Sequence[Timeline] = (),
    ) -> None:
        """Atomically insert a batch of nodes, edges, embeddings and timelines.

        All-or-nothing (no status changes or deletes). Used by the multi-write
        paths that compute their full output in Python before persisting —
        ingest (``store_decomposition``) and parent/subtopic synthesis — so a
        mid-operation failure cannot leave a partial graph.

        Unlike the `store_*` methods, nodes, edges and embeddings are
        **insert-only, not upsert**: ids are assumed new (these are
        freshly-created records). Re-writing an existing id through this path is
        a caller error, not an update.

        **`timelines` is the exception: it upserts.** A timeline is one record
        holding a list of timepoints, so adding a timepoint is a replacement of
        that record — there is no insert-shaped way to express it. Extraction
        needs both in one batch: a `TIMELINK` edge naming a timeline that was
        never stored resolves to an empty row rather than an error, so the
        failure is silent. Rolling back an upsert therefore means restoring the
        row's *previous* content, not deleting it.

        Each timeline is written on `store_timeline`'s version check, and a
        stale one raises `TimelineConflict` with nothing in the batch written.
        """
        ...

    async def write_timeline_tx(
        self,
        timeline: Timeline,
        *,
        kind: DecisionKind,
        retired_edges: Sequence[NodeEdge] = (),
        new_edges: Sequence[NodeEdge] = (),
        counts: Mapping[str, int] | None = None,
        judge: JudgeRef | None = None,
    ) -> None:
        """Atomically write one timeline decision, with any links it moved.

        The transaction boundary a timeline decision lands through. A split or
        a merge changes the timeline record *and* re-points every `TIMELINK`
        naming the point it touched; written as a `store_timeline` followed by
        two `store_edge` calls per fact, a failure between them would leave the
        record saying the fact had moved while its link still pointed at the old
        date.

        `timeline` upserts, on `write_batch_tx`'s terms: a timeline is one
        record holding its points, its constraints and its rules, so every
        change to it is a replacement of the whole row. `new_edges` are the
        replacement links and `retired_edges` are the originals stamped with
        when they stopped counting; both upsert, since a retirement is a rewrite
        of an edge that already exists. Nothing here is deleted.

        The timeline is written on `store_timeline`'s version check, inside the
        transaction: a stale one raises `TimelineConflict` and no link moves.

        `kind`, `counts` and `judge` describe the decision rather than the
        write, and a bare backend does nothing with them: they are what the
        instrumented wrapper publishes as one act, so the live log names the
        decision with the same word the journal does (EVENT_LOG.md §9). They
        travel on the write because the wrapper sits at this boundary and has
        no other way to learn which of the six decisions it just persisted.

        The four tools that place a mark (creating a timeline, setting its
        reference time, adding a timepoint, linking a fact to one) keep using
        `store_timeline` and `store_edge`. They name no judge and record no
        journal row, so there is no decision here for them to announce.
        """
        ...

    async def reopen_tx(
        self,
        decision: DecisionRecord,
        *,
        retired_edges: Sequence[NodeEdge] = (),
        relation_verdicts: Sequence[RelationVerdict] = (),
    ) -> None:
        """Atomically withdraw one suppression, with the journal row that says so.

        The ninth transaction boundary, and the one a `reopen` lands through.
        None of the eight before it fitted: the suppression layers clear
        differently, a fact pair retires its `assessed` edge, a label pair takes
        a new verdict row, and a kept node or a declined boundary needs neither,
        and the one thing they all share is the journal row, which no other
        boundary takes.

        **The row is the act, not a note about one.** Everywhere else the
        journal is written after the graph write and a lost row costs the
        journal an entry. Here a reopen whose row failed to store would leave a
        pair nominable with nothing saying why, in front of a judge who cannot
        see it was ever declined, which is the argument `record_retention` makes
        for raising rather than swallowing. So the row lands with the change or
        neither does.

        `retired_edges` are `assessed` edges stamped with when they stopped
        counting and by whom; they upsert, since a retirement is a rewrite of an
        edge that already exists, and nothing here is deleted.
        `relation_verdicts` are appended, on `record_relation_verdict`'s terms:
        the table is append-only and a reopen is a row like any other.

        `decision` carries its own kind and judge, so nothing describing the act
        travels beside it: the instrumented wrapper publishes one act read
        straight off the row the journal recorded (`EVENT_LOG.md` §9), and the
        live log names the decision with the word the journal uses.
        """
        ...

    async def write_verbatim_tx(
        self,
        *,
        documents: Sequence[RawDocument] = (),
        segments: Sequence[Segment] = (),
        nodes: Sequence[EpistemicNode] = (),
        edges: Sequence[NodeEdge] = (),
        embeddings: Sequence[EmbeddingRecord] = (),
        timelines: Sequence[Timeline] = (),
        metacontexts: Sequence[Metacontext] = (),
        relation_labels: Sequence[RelationLabel] = (),
        relation_verdicts: Sequence[RelationVerdict] = (),
        decisions: Sequence[DecisionRecord] = (),
        agents: Sequence[Agent] = (),
    ) -> None:
        """Write every record exactly as given, deriving nothing and stamping nothing.

        **The import path's one write, and the only method here that promises
        verbatim.** Restoring a graph from a bundle has to put back the ids and
        the timestamps that were exported, and most of the ordinary writers
        cannot: `store_relation_label` merges the row against whatever is
        already recorded under `(name, kind)`, `record_decision` renders
        `decided_at` through the journal's own padding, and the counter methods
        move a number rather than setting it. A restore that went through them
        would come back subtly different from what it read, which is precisely
        the property the round-trip test exists to deny.

        **Insert-only, not upsert**, on `write_batch_tx`'s terms and for its
        reason: these records are being put into a graph that did not exist a
        moment ago, so every id is new and re-writing one is a caller error
        rather than an update. All-or-nothing, and every section optional. A
        timeline keeps the `version` it arrives with: there is nothing stored
        to compare it against, and advancing it would change the record.
        Sections are independent — nothing here reads one to derive another —
        so a caller may split a large restore across several calls.

        **Not a general-purpose writer.** Every other path has a reason for the
        stamping it does — a journal row's timestamp has to sort against its
        neighbours, a relation label's id has to survive an update because
        journal rows name it — and reaching for this to skip that reasoning
        would put a record in the store that nothing else could have written.
        Import is the caller; a second one needs an argument.
        """
        ...

    async def resegment_tx(
        self,
        document_id: str,
        segments: Sequence[Segment],
        *,
        segmentation: Mapping[str, Any],
    ) -> int:
        """Atomically replace a document's passages, provided nothing cites them.

        The tenth transaction boundary, and the one a `resegment` lands through
        (`dev-docs/SEGMENTATION.md` §5). In one transaction it counts the nodes,
        at any status, whose `source_id` is one of the document's passages as
        stored; refuses with `PassagesCited` if there are any; deletes those
        passages; inserts `segments`; and sets the document's
        `metadata["segmentation"]` to `segmentation`, keeping every other
        metadata key as stored. Returns how many passages it replaced.

        **The check is inside the transaction because the guarantee is.** A
        count in one call and a replacement in the next would let a
        decomposition land between them and leave claims citing passages that
        no longer exist. Each backend makes the check and the writes one unit
        against every other writer it can see: the in-memory store does it
        without yielding to the event loop, SQLite under `BEGIN IMMEDIATE`,
        Postgres with the document row and the node table locked, SurrealDB as
        one `BEGIN ... COMMIT` batch that throws. What it cannot see is a
        decomposition still in flight, one that read the passages before the
        re-cut and writes its nodes after it: nothing refuses that write, and
        its nodes cite passages that are gone.

        **The one delete of something a reader may have seen.** The replaced
        passages carry no judge and nothing cites them, which the check
        proves, and the cut they made is kept in `segmentation["history"]`;
        retiring them instead would put a status filter on every reader of
        segments (§5.3).

        `segmentation` is computed by the caller from the document as it read
        it, so two re-cuts of one document at once keep the later one's
        history, last writer wins, as `write_timeline_tx`'s timeline does.
        `segments` are inserted rather than upserted: they are new passages,
        and an id already stored is a caller error. A passage naming another
        document is refused by `require_own_passages` before anything is read.
        Raises `KeyError` when the document does not exist, having changed
        nothing.
        """
        ...

    # --- Embeddings ---

    async def store_embedding(self, embedding: EmbeddingRecord) -> str:
        """Store an embedding record. Returns the embedding id."""
        ...

    async def get_embeddings_for_item(
        self, item_id: str, model_id: str | None = None
    ) -> Sequence[EmbeddingRecord]:
        """Get embeddings for an item, optionally filtered by model."""
        ...

    async def get_embeddings_for_items(
        self, item_ids: Sequence[str], *, model_id: str | None = None
    ) -> dict[str, list[EmbeddingRecord]]:
        """`get_embeddings_for_item` for many items in one round-trip.

        **Every requested id is a key**, mapping to `[]` when the item has no
        embeddings — including ids that are not items at all. Callers iterate
        the map, so absence must mean "you did not ask" rather than "there were
        none". Repeated ids collapse; an empty request returns `{}` without
        touching the store.

        Vectors are the heaviest rows in the store, and every phase of `reflect`
        that compares them was reading them one item at a time. Backends must
        answer in a bounded number of statements.
        """
        ...

    async def vector_search(
        self,
        query_vector: list[float],
        model_id: str,
        *,
        k: int = 10,
        node_type: NodeType | None = None,
        statuses: frozenset[NodeStatus] = frozenset({NodeStatus.ACTIVE}),
    ) -> Sequence[tuple[str, float]]:
        """Find the k nearest items by vector similarity.

        Returns a sequence of (item_id, similarity_score) pairs,
        ordered by descending similarity.

        `statuses` says which nodes may be nominated, and the default preserves
        the guard this method used to enforce by construction: only ACTIVE nodes
        come back, so nothing resurfaces a claim the graph has retired.

        It is a *set* because recurrence needs two at once. A claim
        retired as HISTORICAL becoming true again can only be judged if the
        historical twin is nominated beside the active candidates — otherwise
        nobody is ever asked, and ingest quietly writes a second node saying
        what the first one said. Passing `{ACTIVE, HISTORICAL}` is what makes
        the `recurs` verdict reachable at all.

        **CORRECTED is never a sensible member.** A node retired for being
        wrong has no route back, so nominating it invites a verdict that cannot
        be recorded. Nothing here refuses it — a caller auditing corrections has
        a real use — but no retrieval path should ask for it.

        `k` counts results the caller can use, not rows examined, so a backend
        must not truncate before filtering.
        """
        ...

    # --- Lexical search ---

    async def text_search(
        self,
        terms: Sequence[str],
        *,
        corpus: Literal["nodes", "segments"],
        k: int = 10,
        node_type: NodeType | None = None,
        statuses: frozenset[NodeStatus] = frozenset({NodeStatus.ACTIVE}),
        verify_containment: bool = False,
    ) -> Sequence[tuple[str, float]]:
        """Ids and BM25 scores for documents matching ANY term, best first.

        The counterpart to `vector_search`, and it fails in the opposite
        direction: cosine similarity has no notion of term rarity, so a node
        reachable only by a rare token — a ticket id, an error code — is
        unreachable today (`dev-docs/LEXICAL_SEARCH.md` §1). IDF is exactly the
        missing statistic.

        **A term is a conjunction; terms are ORed.** `"JIRA-4417"` analyzes to
        several tokens and matches only documents containing all of them, which
        is what separates it from `JIRA-4418`; a term absent from the corpus
        contributes nothing rather than excluding everything. Terms arrive
        pre-split so every backend agrees on what the terms *are* before they can
        disagree about anything else.

        **`verify_containment` splits the hits by adjacency**, for callers whose
        terms were *declared* rather than guessed at (§10, R2/R8). Candidates
        still come from the same token match — an exact-containing document
        necessarily contains the tokens, so nothing is missed and `JIRA-44170`
        is still excluded before any string is compared — and are then
        partitioned by whether they hold a term literally, up to the analyzer's
        folding and without stemming (`bm25.contains_term`). Containing
        documents rank first and are **exempt from the zero rule**: their
        evidence is the containment, not the score, so a term whose common half
        sits at the IDF floor still returns the document that spells it out.
        Score orders each half internally, and the rest of the hits are
        truncated at `> 0` as always. Off by default: the fallback path infers
        its terms from the query and has no exactness to verify.

        **Scores are strictly positive** — unless `verify_containment` rescued
        a hit, whose score is reported as measured and may be zero. Otherwise a
        match whose BM25 score is `0.0` — the IDF floor, which a term more
        common than half the corpus falls to — is not a result. Every backend
        enforces this; it is part of the contract, not an optimisation. The
        floor zeroes the *score*, not the *match*, and a zero-scored row
        surviving into rank fusion would arrive at an arbitrary tie rank and
        fuse almost as strongly as the best real hit (§10, R1).

        **One call scores one corpus partition.** With `corpus="nodes"`,
        `node_type` is required: node tables carry their own BM25 statistics, so
        IDF's N is per type and a merged multi-type list would sort incomparable
        numbers. Measured: the same term with the same hit count scores `0.0` in
        a 4-row table and `0.9615` in a 10-row one. The caller makes one call
        per type and fuses *ranks*, which are the only thing that may cross a
        table boundary (§10, R5/R6). Raises `ValueError` if `node_type` is
        omitted for the node corpus.

        `statuses` mirrors `vector_search` exactly — same default, same meaning,
        same plurality — so the two seed routes cannot disagree about whether a
        node exists. Without it a CORRECTED node — a claim concluded *wrong* —
        comes back as a lexical seed, ranked high precisely when it holds a rare
        identifier (§10, R7). Ignored for `corpus="segments"`; segments have no
        status.

        It was singular until retrieval began returning historical nodes by
        default. A hybrid search asks both routes with one set, and had this
        stayed singular the lexical half would have been the one that could not
        see them — a node reachable only by a rare identifier would have gone
        missing exactly when the caller asked for history.

        Filtering by status does **not** change the corpus IDF is computed over.
        The index counts every row in the table whatever its status, so scores
        drift slightly as nodes retire — harmless under rank fusion, and stated
        here so nobody chases it as a bug. A backend that scored only the rows
        it was about to return would compute different numbers from the same
        graph.
        """
        ...

    async def get_nodes_by_source(
        self, source_ids: Sequence[str]
    ) -> dict[str, list[EpistemicNode]]:
        """Nodes extracted from each segment, keyed by the segment's id.

        The bridge a segment hit crosses to reach the graph. `store_decomposition`
        is agent-driven, so a fact written as "the deployment ticket was closed"
        never contains the identifier that was in the source text — and no search
        of any kind recovers it from nodes. The segment kept the raw text, and a
        node's `source_id` is its `Segment.id`, so a segment hit answers *the id
        is in this passage; here is what we concluded from it*
        (`LEXICAL_SEARCH.md` §1.1).

        **Every requested id is a key**, mapping to `[]` where nothing was
        extracted from that segment — including ids that are not segments at
        all. Callers iterate the map, so absence must mean "you did not ask"
        rather than "there were none", exactly as in `get_edges_for`. Repeated
        ids collapse; an empty request returns `{}` without touching the store.

        Nodes come back at **any status**; the caller applies the same gate it
        applies to direct lexical seeds, or the bridge is a side door around it
        (§10, R7).

        Batched — a bounded number of statements, not one per id.
        """
        ...

    # --- Timelines ---

    async def store_timeline(self, timeline: Timeline) -> str:
        """Store a timeline if nobody has written it since it was read. Returns the id.

        **Compare-and-set on `version`** (`next_timeline_version`). The write
        lands only when the store holds the version `timeline` carries, no record
        counting as 0, and the stored record carries one more; otherwise it
        raises `TimelineConflict` and the record is unchanged. The argument is
        not modified, so a caller that writes the same timeline twice reads it
        back between the two.

        Every timeline write takes this check except `write_verbatim_tx`, which
        restores the version a bundle carries.
        """
        ...

    async def get_timeline(self, timeline_id: str) -> Timeline | None:
        """Retrieve a timeline by id."""
        ...

    async def query_timelines(self) -> Sequence[Timeline]:
        """Retrieve all timelines."""
        ...

    # --- Metacontexts ---

    async def store_metacontext(self, mc: Metacontext) -> str:
        """Store a metacontext. Returns the metacontext id."""
        ...

    async def get_metacontext(self, mc_id: str) -> Metacontext | None:
        """Retrieve a metacontext by id."""
        ...

    async def query_metacontexts(
        self,
        *,
        status: NodeStatus = NodeStatus.ACTIVE,
    ) -> Sequence[Metacontext]:
        """Query metacontexts by status."""
        ...

    # --- Relation labels ---

    async def store_relation_label(self, label: RelationLabel) -> str:
        """Store a relation label, or update its description and metadata.

        **Those are the only fields an update may move.** `name` cannot change,
        because edges join to it by string; `kind` cannot, because the kind is
        in force on the edges and this record only mirrors it. Said here rather
        than left to the callers, or the next one discovers the update path is
        wider than the design.

        Uniqueness is `(name, kind)` within a graph, enforced by the writer —
        the same name under a different kind is a different record, because the
        kind decides whether retrieval follows the edge.
        """
        ...

    async def get_relation_label(self, name: str, kind: str) -> RelationLabel | None:
        """The record for one label, or None if it has none.

        **`None` is the ordinary answer on any graph that predates this**, and
        every caller must degrade to today's behaviour rather than refuse. A
        label without a record is not an error; it is a graph nobody has touched
        since the record existed.
        """
        ...

    async def query_relation_labels(self) -> Sequence[RelationLabel]:
        """Every relation label record in the active graph. Unordered."""
        ...

    # --- Relation verdicts: the FC1 suppression index ---

    async def record_relation_verdict(self, verdict: RelationVerdict) -> str:
        """Append one verdict about a pair of relation labels. Returns its id.

        **Append-only, and nothing here updates or deletes a row.** That is what
        makes a denormalised suppression index legitimate: it cannot drift from
        the journal row that also records the decision.

        Two rows for one pair are allowed and are not a bug — a second agent
        disagreeing is a second judgment, and both survive. What must not
        produce a row is a *retry*: the caller refuses an identical verdict from
        the same judge before reaching this method.
        """
        ...

    async def judged_relation_pairs(self) -> set[tuple[str, str]]:
        """Every label pair this graph has judged, as sorted id pairs.

        The read `sweep_similar_relation_pairs` does once per sweep, deliberately
        the whole set rather than a per-pair lookup: the nominator holds every
        candidate pair in memory already, and a query per pair would put the
        cost on the graph with the most labels — the one this exists for.

        Keyed by `relation_pair_key`, so a pair judged as `(b, a)` suppresses a
        nomination of `(a, b)`.

        **A pair whose newest row is `reopened` is not in the set**, which is
        how `reopen` puts a label pair back on the worklist. Every backend
        derives this through `standing_relation_pairs` rather than expressing it
        as a query, because a suppression index two backends spell differently is
        one that can disagree about what has been judged.
        """
        ...

    async def relation_verdicts_for(self, label_ids: Sequence[str]) -> Sequence[RelationVerdict]:
        """Every verdict covering exactly this pair of label ids, newest first.

        The write path's read, and separate from `judged_relation_pairs`
        because it needs what the sweep does not: the verdict itself and who
        recorded it. A retry is refused on both, and a confirmation is
        recognised by the verdict matching while the judge does not — neither
        question can be answered from a set of pairs.

        Order is unspecified beyond newest first, and only the newest-first part
        is relied on: `_journal_pair_judgment` cites the **oldest** decision for
        a pair and reads that from the journal, not from here.
        """
        ...

    async def query_relation_verdicts(self) -> Sequence[RelationVerdict]:
        """Every relation verdict in the active graph. Unordered.

        The reader's read, and the third for a reason: `judged_relation_pairs`
        strips each row to its pair for the sweep, and `relation_verdicts_for`
        answers for one pair at a time for the write path — so neither could
        show an agent what was decided, or why, across the vocabulary. That is
        what `list_relations` surfaces, and it is the whole point of requiring
        `because`: a verdict nobody can read back marks the pair judged without
        saying whether it was examined or waved through.

        Whole-table on purpose, mirroring `query_relation_labels`: the caller
        groups in memory, and the table is structurally small — at most two
        rows per pair.
        """
        ...

    # --- Reflection bookkeeping ---

    async def get_reflect_counter(self) -> int:
        """Stores recorded in the active graph since its last reflect.

        The counter belongs to the graph, not the process: it lives beside the
        data it describes, so a persistent graph carries it across server
        restarts and client reconnects, and switching graphs switches counters.
        Absent state reads as 0.
        """
        ...

    async def bump_reflect_counter(self) -> int:
        """Record one store against the active graph. Returns the new count."""
        ...

    async def set_reflect_counter(self, count: int) -> None:
        """Put the active graph's counter at exactly `count`.

        **Import's method, and it has no other caller.** Everything else moves
        the counter by one, or back to zero through `complete_reflect_round`,
        because the count means *stores since the last reflect* and no ordinary
        act knows a number to assert.
        A restored graph does: it carries the count its bundle recorded, and
        bumping in a loop to reach it would be the same write said N times.
        """
        ...

    async def get_reflect_threshold_override(self) -> int | None:
        """The active graph's threshold override, or None if it has none.

        Stored beside the counter and scoped the same way, so a graph carries
        its own answer to "how many stores before you suggest reflecting?"
        across restarts. None means the graph follows the process default —
        deliberately not the default's current *value*, so that changing the
        configured default later still reaches graphs that were once overridden
        and then cleared.
        """
        ...

    async def set_reflect_threshold_override(self, threshold: int | None) -> None:
        """Set the active graph's threshold override, or clear it with None."""
        ...

    async def get_reflect_round(self) -> int:
        """How many reflects on the active graph have counted as rounds.

        The clock a deferral is measured on. A round is a reflect that completes
        with at least one store since the previous reflect, so an agent
        reflecting twice in a row does not age a deferral by two. Stored beside
        the reflect counter and scoped the same way; absent state reads as 0.
        """
        ...

    async def set_reflect_round(self, round: int) -> None:
        """Put the active graph's reflect round at exactly `round`.

        **Import's method**, on `set_reflect_counter`'s terms: a restored graph
        carries the round its bundle recorded. A completed reflect moves the
        round through `complete_reflect_round` instead, never through this.
        """
        ...

    async def complete_reflect_round(self) -> ReflectCompletion:
        """Close a completed reflect on the active graph, as one atomic step.

        Record a completed attempt and zero the reflect counter, adding one to
        the round when the counter was above zero. Return what was cleared and
        the resulting round. The reset, advance and completion record commit
        together so a failed write preserves the previous attempt and the
        count that justifies advancing the round.
        """
        ...

    async def get_last_reflect_attempt(self) -> ReflectAttempt | None:
        """Return the active graph's last reflect attempt, if one was recorded."""
        ...

    async def set_last_reflect_attempt(self, attempt: ReflectAttempt) -> None:
        """Replace the active graph's last attempt. The counter and round stay unchanged."""
        ...

    # --- Backup bookkeeping ---
    #
    # The reflect counter's four methods again, for a second question. The two
    # counters move together and are zeroed by different acts: reflecting clears
    # one, a successful backup clears the other, and a graph that has been
    # consolidated for months without ever being written out has a small reflect
    # count and a large backup one. One counter serving both would have to be
    # reset by whichever came first, and the other question would go unanswered.

    async def get_backup_counter(self) -> int:
        """Stores recorded in the active graph since its last backup.

        Belongs to the graph rather than the process, for the reflect counter's
        reason: it lives beside the data it describes, so it survives a restart
        and switching graphs switches counters. Absent state reads as 0.
        """
        ...

    async def bump_backup_counter(self) -> int:
        """Record one store against the active graph. Returns the new count."""
        ...

    async def reset_backup_counter(self) -> int:
        """Zero the active graph's backup counter. Returns the count before it.

        Called by a backup that succeeded, and by nothing else: a counter zeroed
        by an attempt would say a graph was safe on the strength of a write that
        failed.
        """
        ...

    async def set_backup_counter(self, count: int) -> None:
        """Put the active graph's backup counter at exactly `count`.

        Import's method, on `set_reflect_counter`'s terms and for its reason.
        """
        ...

    async def get_backup_threshold_override(self) -> int | None:
        """The active graph's backup threshold override, or None if it has none.

        Stored beside the reflect counter and scoped the same way. None means
        the graph follows the process default — deliberately not the default's
        current *value*, so changing the configured default later still reaches
        a graph that was once overridden and then cleared.
        """
        ...

    async def set_backup_threshold_override(self, threshold: int | None) -> None:
        """Set the active graph's backup threshold override, or clear it with None."""
        ...

    async def get_merge_overrides(self) -> MergeOverrides:
        """The active graph's own merge settings, where it has set any.

        Stored beside the reflect counter and scoped the same way, so a graph
        carries its own answers across restarts. Every field defaults to `None`,
        meaning *follow the process default*; a graph that has never been
        configured returns an all-`None` record rather than raising.
        """
        ...

    async def set_merge_overrides(self, overrides: MergeOverrides) -> None:
        """Replace the active graph's merge overrides.

        Whole-record rather than per-field, so "clear this one" and "leave this
        one alone" cannot be confused: the caller reads, edits and writes back.
        A `None` field clears that override.
        """
        ...

    async def get_deferral_overrides(self) -> DeferralOverrides:
        """The active graph's own deferral settings, where it has set any.

        Stored beside the reflect counter and scoped the same way. A graph that
        has never been configured returns an all-`None` record rather than
        raising: every field independently answers *follow the process default*.
        """
        ...

    async def set_deferral_overrides(self, overrides: DeferralOverrides) -> None:
        """Replace the active graph's deferral overrides.

        Whole-record for `set_merge_overrides`' reason: the caller reads, edits
        and writes back. A `None` field clears that override.
        """
        ...

    async def get_warning_overrides(self) -> WarningOverrides:
        """The active graph's own advisory policy, where it has set any.

        Stored beside the reflect counter and scoped the same way. A graph that
        has never been configured returns an empty record rather than raising —
        every field independently answers *follow the process default*.
        """
        ...

    async def set_warning_overrides(self, overrides: WarningOverrides) -> None:
        """Replace the active graph's advisory-policy overrides.

        Whole-record rather than per-field, so *clear this one* and *leave this
        one alone* cannot be confused: the caller reads, edits and writes back.
        """
        ...

    async def get_require_judge(self) -> bool | None:
        """This graph's own answer to *must a write name a judge?*, or None.

        Stored beside the reflect counter and scoped the same way. `None` means
        the graph follows the process default (`EPIMEMER_REQUIRE_JUDGE`).

        **Off is the default, and blank means unknown either way** (§3.3). For
        many graphs it does not matter who judged; for others the user wants
        every write tied to an agent or a person, and this is where they say so.
        Turning it on is not retroactive: the rows that had no judge still have
        none, and still mean *unknown*.
        """
        ...

    async def set_require_judge(self, required: bool | None) -> None:
        """Set this graph's answer, or clear it with None.

        Never reachable from an MCP tool. `configure_reflection` and
        `configure_merge` are agent-callable because they tune how eagerly the
        system nominates things; this is a gate on the agent itself, and a gate
        the agent can open is decoration. Same channel as the approved-id list:
        an environment variable read at connect, and a CLI subcommand.
        """
        ...

    # --- Agents (REVIEW_MODE.md §2) ---

    async def get_agent(self, agent_id: str) -> Agent | None:
        """The agent with this id in the active graph, or None.

        Agents live in their own per-graph table rather than as graph nodes:
        as nodes they would surface in `search` and be swept by `reflect`, and
        two agents with similar descriptions are not a topic to merge (§2.5).
        """
        ...

    async def upsert_agent(self, agent: Agent) -> None:
        """Write the agent whole, replacing any record under the same id.

        Whole-record for `set_merge_overrides`' reason: the caller reads, edits
        and writes back, so *append a description* and *leave the descriptions
        alone* cannot be confused. The append-only rule lives in
        `with_description`, not here — a backend does not get to hold a policy
        the other backend could hold differently.
        """
        ...

    async def list_agents(self) -> list[Agent]:
        """Every agent in the active graph. Unordered."""
        ...

    async def delete_agent(self, agent_id: str) -> None:
        """Remove one agent record from the active graph. A no-op if it is absent.

        **The one hard delete on this protocol, and it is gated outside it.**
        Nothing else here deletes a record, for the reason the journal is
        append-only: a `judged_by` holds a key, and the key has to keep
        resolving to a name for as long as anything carries it. So the only
        record this may be called for is one nothing carries, which
        `judge_usage` establishes and `epimemer agents delete` refuses without.

        The gate is the caller's rather than the backend's, on the rule the
        require-a-judge policy follows: a backend holding a policy is a second
        place for it to differ.
        """
        ...

    async def judge_usage(self, agent_ids: Sequence[str]) -> JudgeUsage:
        """How much of this graph names any of these keys.

        A **set** of keys rather than one, for `query_decisions`' reason:
        consolidating two records rewrites no rows, so *this judge* is
        `agent_aliases`, and a scan over the current key alone would report an
        absorbed judge's history as nobody's. An empty list matches nothing and
        returns zeroes, which is a caller that named a judge with no keys.

        Counts, not rows: the answer is shown to a person deciding whether to
        delete or retire, and the ids would be a list nobody could read.
        Backends answer it with aggregates rather than by materialising the
        graph — it runs on the biggest tables there are.
        """
        ...

    async def get_approved_agent_ids(self) -> list[str]:
        """The ids the **user** has admitted to this graph.

        Stored beside the reflect counter and scoped the same way, so a graph
        carries its own answer across restarts. A graph nobody has configured
        returns an empty list, which refuses every claim — that is the intended
        reading, not a gap: an agent that could admit its own id would be
        asserting its own identity, and *"a different agent reviewed this"*
        would be self-asserted again (§2.2).

        Approval is **per graph**, so a judge approved for one graph is not
        approved for the next; `use_graph` re-validates for that reason.
        """
        ...

    async def set_approved_agent_ids(self, ids: list[str]) -> None:
        """Replace the active graph's approved-id list.

        Never reachable from an MCP tool. The two writers are the elicitation
        path, whose answer came from the user through their own client, and the
        `epimemer agents confirm` CLI (§2.3) — plus config seeding at connect,
        which is the same user saying it a third way.
        """
        ...

    async def get_judge_confirmations(self) -> list[JudgeConfirmation]:
        """The seats the **user** has confirmed a judge in, for this graph.

        Stored beside the approved-id list and scoped the same way, so a
        confirmation outlives the server process that asked for it (§2.6): a
        reconnect restarts the server, and nothing about who is behind the name
        changed. A graph nobody has confirmed a judge in returns an empty list,
        which asks on every claim.

        Newest last. The list is bounded by count rather than by age, so a
        dropped entry is a seat that asks again, never a confirmation that ran
        out.
        """
        ...

    async def set_judge_confirmations(self, confirmations: list[JudgeConfirmation]) -> None:
        """Replace the active graph's confirmation list.

        Never reachable from an MCP tool as a free-standing write. The one
        writer is `claim_agent`, after the user answered the picker through
        their own client, which is what makes a stored confirmation mean a
        person saw it.
        """
        ...

    # --- The decision journal (REVIEW_MODE.md §4) ---

    async def record_decision(self, record: DecisionRecord) -> str:
        """Append one judgment to the active graph's journal. Returns its id.

        **Append is the only write.** There is no update and no delete on this
        protocol, and that absence is the design rather than an omission: a
        reversal, a confirmation and an overturn are all new rows pointing back
        at old ones (§4). A backend that offered an edit would let review state
        become mutable in one place and derived in another, which is the shape
        every drifted lookup table before it was.

        Written *after* the decision it records has succeeded, so a refused
        write leaves no row. The two are not one transaction: a lost row costs
        the journal an entry, while a row for a write that never landed would
        have review chasing a decision the graph never made.
        """
        ...

    async def get_decision(self, decision_id: str) -> DecisionRecord | None:
        """One journal row by id, or None."""
        ...

    async def query_decisions(
        self,
        *,
        agent_ids: Sequence[str] | None = None,
        kinds: Sequence[DecisionKind] | None = None,
        subject_id: str | None = None,
        subject_ids: Sequence[str] | None = None,
        reviews: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[DecisionRecord]:
        """Journal rows matching every filter given, newest first.

        Every read review mode needs (by judge, kind, subject, review pointer
        and time), in one method because they compose: *"what did agent-1
        decide yesterday"* is two of them, and a method per filter would make
        the composition the caller's problem.

        `agent_ids` matches `judged_by.agent_id` against **any** of them, and
        never the digest — a judge that re-described itself is the same judge,
        which is the whole reason the id is assigned rather than derived from
        the description (§2.1). Rows with no judge match no id, since unknown is
        not an id, and an empty list matches nothing rather than everything: it
        is a caller that named a judge with no ids, not a caller that named
        none.

        **A list rather than one id, because a judge is a set of keys**.
        Consolidating two records that were always one agent rewrites no rows —
        the survivor gains the other's id as a former id and lookup resolves
        through the list — so *this judge's decisions* is a query over
        `agent_aliases`, which is a single id for every judge that has never
        been consolidated.

        `subject_ids` is the batched form of `subject_id`: a row matches when
        its subjects include **any** of them. It exists because a nominator
        reads the verdicts on its whole candidate population, and one query per
        node is the round trip already measured out of `gather_pending_review`.
        An empty list matches nothing, on `agent_ids`' rule: it is a caller that
        named a set of subjects and the set was empty. Given with `subject_id`,
        both have to hold.

        `since` is inclusive and `until` exclusive, the half-open convention
        `query_changes` already uses, so adjacent windows neither overlap nor
        drop a row on the boundary.

        `limit` truncates in **journal order** — newest first — which is not the
        order review presents results in (§6.2). A caller that re-sorts has to
        fetch enough rows to sort, and the cap it reports is its own.
        """
        ...

    async def reviewed_decision_ids(self, decision_ids: Sequence[str]) -> set[str]:
        """Which of these ids some other row `reviews`.

        The batch form of *"has anyone checked this"*, which is what makes
        `unreviewed` derived from existence rather than stored as a flag (§3.4).
        One query for a page of results rather than one per row.
        """
        ...

    async def count_decisions_by_graph(
        self,
        databases: Sequence[str],
        *,
        agent_ids: Sequence[str] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, int]:
        """How many journal rows each named graph holds — counts and nothing else.

        The locator behind `review()`'s `elsewhere`. A reviewer checking a
        *later, different* agent's work does not know which graphs that agent
        worked in; the agent that made the decisions switched them itself and
        never needed telling.

        **A count, deliberately, and never a row.** `subject_ids` are node ids,
        and a node id resolves only in the graph that holds it — so rows read
        out of another graph would arrive readable but not actionable, and every
        write path is single-graph anyway. What a reviewer needs from here
        is *where else to look*; the looking is `use_graph` then `review()`,
        which stays the fallback and is not a workaround.

        **A locator may overcount and must never undercount.** Only the filters
        `query_decisions` already implements are mirrored here — `agent_ids`,
        `since`, `until` — and the narrowings a reviewer applies while browsing
        (`certainty_ceiling`, `mode="unreviewed"`) are not. Every filter
        reimplemented for a second read is somewhere the two can disagree, and a
        locator that disagrees with the reader it points at is worse than one
        that is plainly wider: too high sends a reviewer to look and find less,
        too low leaves them not looking at all.

        A graph that cannot be read — deleted between listing and counting — is
        **omitted** rather than counted zero, because the caller reports the
        difference and *nothing there* is not *not checked*.

        Naming a graph must not create it. On SurrealDB the read borrows the
        connection and takes the guard's mover turn for the whole sweep, so the
        counts are of one instant and nothing else runs during it; the
        in-memory backend indexes a dict and borrows nothing.
        """
        ...

    # --- Multi-graph management ---

    @property
    def backend_name(self) -> str:
        """Short, human-readable backend kind (e.g. "memory", "surrealdb").

        Surfaced to the visualization UI so a viewer can tell instantly whether
        they are looking at an ephemeral in-memory store or a persistent one.
        Every backend implements it explicitly — no duck-typing on the class
        name — so the label stays stable if a class is renamed.
        """
        ...

    @property
    def location(self) -> str:
        """Where this backend keeps its graphs, as prose a user can act on.

        The in-memory store answers with the process, SurrealDB with its URL
        and namespace, SQLite with its directory. `list_graphs` and the startup
        log line report it, so "where did my data go" always has an answer the
        server gave rather than one the user has to reconstruct from its
        configuration.
        """
        ...

    @property
    def current_database(self) -> str:
        """The name of the currently active database/graph."""
        ...

    @property
    def graph_guard(self) -> GraphGuard:
        """Keeps the active graph still while a logical operation uses it.

        Every backend has one and none of them may skip it: the active graph is
        process state everywhere, so a switch landing mid-operation sends the
        rest of that operation to another graph on the in-memory backend as
        surely as on SurrealDB.

        Callers take `using()`; the two things that move the graph —
        `switch_database` and the `viz_list_*` borrow — take `moving()`
        themselves. See `storage/active_graph.py` for why the boundary is the
        logical operation rather than the query.
        """
        ...

    async def list_databases(self) -> list[str]:
        """List available databases/graphs."""
        ...

    async def switch_database(self, database: str) -> None:
        """Switch to a different database/graph."""
        ...

    async def delete_database(self, database: str) -> None:
        """Delete a database/graph permanently."""
        ...

    # ----------------------------------------------------------------
    # VIZ / ADMIN READS — these methods MUST NEVER be registered as
    # MCP tools or imported in epimemer/mcp/. They return potentially
    # large result sets intended for the visualization dashboard only.
    # ----------------------------------------------------------------

    async def viz_list_nodes(
        self,
        database: str,
        *,
        historical_status: NodeStatus = NodeStatus.ACTIVE,
    ) -> Sequence[EpistemicNode]:
        """List all nodes in a graph, for visualization snapshot.

        Reads from the specified database without switching the active connection.
        """
        ...

    async def viz_list_edges(
        self,
        database: str,
    ) -> Sequence[NodeEdge]:
        """List all edges in a graph, for visualization snapshot.

        Reads from the specified database without switching the active connection.
        """
        ...

    async def viz_list_timelines(
        self,
        database: str,
    ) -> Sequence[Timeline]:
        """List all timelines in a graph, with their timepoints embedded.

        Distinct from `query_timelines`, which reads the *active* graph: the hub
        asks a single session for any of the graphs it can see, so this must
        name its target and leave the active connection where it found it.
        """
        ...

    async def viz_list_metacontexts(
        self,
        database: str,
    ) -> Sequence[Metacontext]:
        """List all active metacontexts in a graph, for visualization.

        The dashboard filters by metacontext, and `has_metacontext` edges carry
        only ids: without the metacontexts themselves a viewer could offer no
        better than a list of UUIDs.
        """
        ...

    async def viz_list_relation_labels(
        self,
        database: str,
    ) -> Sequence[RelationLabel]:
        """List every relation label record in a graph, for visualization.

        The vocabulary a graph has coined, with whatever prose describes it. An
        edge carries the label as a bare string, so without these the dashboard
        can show what a relation is *called* and nothing about what it means.

        A graph written before labels had records answers with an empty list, exactly as one
        with no relations at all does — the two are indistinguishable here and
        do not need distinguishing, because the viewer falls back to the labels
        on the edges either way.
        """
        ...

    async def viz_list_decisions(
        self,
        database: str,
        *,
        kinds: Sequence[DecisionKind] | None = None,
    ) -> Sequence[DecisionRecord]:
        """Journal rows of the kinds asked for in a graph, newest first.

        Distinct from `query_decisions`, which reads the *active* graph: the
        snapshot draws any graph the hub can see, and a boundary proposal a
        judge declined there must not be drawn as waiting for review. So this
        names its target and leaves the active connection where it found it.
        `kinds` left out means every row. A graph that does not exist answers
        with an empty list, as the other `viz_list_*` reads do.
        """
        ...

    async def viz_list_embeddings(
        self,
        database: str,
        *,
        item_ids: Sequence[str] | None = None,
        model_id: str | None = None,
    ) -> Sequence[EmbeddingRecord]:
        """Embedding records in a graph, for a viewer that lays nodes out by meaning.

        Distinct from `get_embeddings_for_items`, which reads the *active*
        graph: the hub asks a session for any graph it can see, so this names
        its target and leaves the active connection where it found it.

        `item_ids` left out means every embedding the graph holds. A list
        restricts the answer to those items, and an empty list matches nothing.
        `model_id` restricts it to one model. An item with no embedding adds
        nothing to the answer, and a graph that does not exist answers with an
        empty list, as the other `viz_list_*` reads do. The order is the
        backend's own, so a caller that needs one sorts.
        """
        ...


async def judge_aliases(storage: StorageBackend, handle: str) -> list[str]:
    """Every id whose journal rows belong to the judge `handle` names.

    A handle is a name, an id, or an id this judge used to be recorded under
    , so this is the one place *which judge did the caller mean* is
    answered — and the answer is a **set**, because consolidating two records
    that were always one agent rewrites no rows: the survivor gains the other's
    id as a former id, and lookup resolves through the list.

    It sits beside the protocol rather than at the MCP boundary because both
    layers need it: the review tool resolves what a reader asked for, and
    `apply_review`'s duplicate check resolves the judge already bound. A judge
    that has never been consolidated yields a list of one, and the query is what
    it always was.

    **A handle naming no judge here resolves to itself.** The caller may be
    asking about an id whose agent record this graph never held — an approved id
    nothing has claimed, or a row written elsewhere — and answering with nothing
    would read as a judge that decided nothing.
    """
    agent = resolve_agent(await storage.list_agents(), handle)
    return agent_aliases(agent) if agent is not None else [handle.strip()]
