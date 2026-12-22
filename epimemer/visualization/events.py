"""Event types for real-time visualization.

Two categories of events:

1. Graph events — mutations to the knowledge graph (nodes, edges, embeddings)
2. Pipeline events — Petri net execution state (transitions firing, tokens moving)

All events are Pydantic models that serialize cleanly to JSON for WebSocket transport.
The event schema is the contract between producers (storage, pipeline) and consumers
(any visualization frontend). Renderers are decoupled — they only depend on these types.
"""

from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

from epimemer.core.advisories import AdvisoryAction, AdvisoryKind
from epimemer.core.temporal import ValidityInterval
from epimemer.core.types import (
    DecisionKind,
    EpistemicNode,
    Fact,
    Inference,
    Metacontext,
    NodeEdge,
    Recurrence,
    RelationLabel,
    Timeline,
    Timepoint,
    TimepointKind,
    Topic,
)
from epimemer.pipelines.reflection.boundaries import BoundaryProposal
from epimemer.pipelines.timeline.ordering import (
    Bounds,
    OrderingGraph,
    active_timepoints,
    bounds_for,
    build_graph,
    contested_points,
)
from epimemer.pipelines.timeline.recurrence import (
    OCCURRENCE_CAP,
    Occurrence,
    materialised_ids,
    occurrences_in_window,
)


def _now() -> datetime:
    return datetime.now(UTC)


# --- Shared view models ---
# Used by both events and HTTP snapshot endpoints. These are the canonical
# shape that the frontend receives — a single contract for all node/edge data.


class NodeView(BaseModel):
    """Unified node representation for events and snapshots."""

    node_id: str
    node_type: str  # "topic" | "fact" | "inference"
    content: str
    # A topic's prose about what it covers, empty on everything else. Sent
    # rather than left to the panel to fetch, because the panel has no reader
    # for a node beyond this view, and for a topic node created from a tag it
    # is the whole of what the tooltip can say: `issue-53` names nothing a
    # viewer can act on.
    description: str = ""
    # "active" | "corrected" | "historical" | "merged" | "archived", plus the
    # legacy "superseded" on graphs written before the supersession split.
    status: str
    source_id: str | None = None  # tag/entity topics have no segment origin
    extraction_method: str
    # Null when nobody rated the node. Substituting the 0.5 default here
    # would put a number on a tooltip that no agent ever supplied — a false
    # statement about the graph, and the cheaper honest answer is for the panel
    # to render a dash.
    confidence: float | None
    retrieved_at: datetime | None  # None until a search has returned it
    created_at: datetime
    graph: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class EdgeView(BaseModel):
    """Unified edge representation for events and snapshots."""

    edge_id: str
    src_id: str
    dst_id: str
    edge_type: str
    weight: float = 1.0
    # When the source this edge names asserts the claim was true. A list,
    # because one source can assert several disjoint periods, and empty on
    # every edge type but `sourced_from`, which the edge model enforces.
    #
    # The core model travels as it is rather than through a parallel view type.
    # A view would be a second place the endpoint shapes are written down, and
    # adding a shape would then mean editing both. Here the frontend receives
    # `ValidityInterval` as the graph stores it.
    validity: list[ValidityInterval] = Field(default_factory=list)
    created_at: datetime
    graph: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    # The descriptor of a user-defined relation, the open word beside
    # `edge_type: "related"`; absent on the engine's own edge types. The
    # graph's definitions of these words travel separately as relation labels.
    label: str | None = None


class TimepointView(BaseModel):
    """A point or interval on a timeline.

    `start` is absent for a vague timepoint ("during the Renaissance"). Such a
    point may still have a place: `earliest` and `latest` are where the order
    sources stated puts it, and a point with either of them is drawn as a band
    rather than guessed at a date. A point with neither has no coordinate at
    all and belongs in the tray.

    `earliest` and `latest` are read-time answers, computed from the record and
    never written into it, so retiring a constraint takes a bound away with it.
    They are absent for a dated point, which needs no derived position, and for
    a contested one, whose order cannot be trusted to give it one.
    """

    timepoint_id: str
    start: datetime | None = None
    end: datetime | None = None
    label: str | None = None
    # Derived from the dates every time, so the panel and the tools agree on
    # what kind of point this is without the record storing an answer.
    kind: TimepointKind = "vague"
    earliest: datetime | None = None
    latest: datetime | None = None
    # A point whose stated order cannot hold, with the dispute that says so. A
    # dated contested point keeps its date: what is in doubt is the order, not
    # the date a source gave.
    contested: bool = False
    temporal_contradiction_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class OccurrenceView(BaseModel):
    """One occurrence of a recurrence rule, as the panel draws it.

    `occurrence_start` is the identity, the start the rule gave it before any
    move; `start` is where it actually is. `materialised_id` names the timepoint
    somebody turned it into, when there is one, and the panel draws that
    occurrence as an ordinary mark rather than as a bead.
    """

    occurrence_start: datetime
    start: datetime
    end: datetime | None = None
    moved_to: datetime | None = None
    materialised_id: str | None = None


class RecurrenceView(BaseModel):
    """A rule that says something happens over and over, with what it produced.

    Occurrences are computed and never stored, so the ones here are the ones
    inside the window this snapshot chose (`_recurrence_window`), enumerated by
    the same function and under the same cap `query_timeline` uses. `truncated`
    says the cap fired.
    """

    recurrence_id: str
    label: str
    rule_kind: str
    # The first and last occurrence the rule still produces, after any bound
    # change. Either end absent means unbounded in that direction.
    bounds_start: datetime | None = None
    bounds_end: datetime | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    occurrences: list[OccurrenceView] = Field(default_factory=list)
    truncated: bool = False


class BoundaryProposalView(BaseModel):
    """A boundary reflect offers for an edge a source left open.

    Worked out fresh for every snapshot and never stored: a stored answer would
    be a photograph of a derivation that goes stale the moment either claim
    changes (`TIMELINES.md` §5.4).

    Flat, and matched to a strip by `(node_id, source_id, timeline_id)` and then
    by endpoint, because that quadruple is what addresses one period: a claim
    with two sources has two periods, and a source can assert several on
    different clocks.

    Passive, too. The dashboard is the read side, so this says what reflect
    would offer and accepting still goes through `apply_reflection`.
    """

    node_id: str
    source_id: str
    endpoint: Literal["start", "end"]
    at: datetime
    timeline_id: str | None = None
    # The claim the date was read from, and the source that dated it. The
    # evidence is a node in the graph, so a reviewer can go and read it.
    because_id: str
    because_source_id: str
    graph: str


class MetacontextView(BaseModel):
    """A metacontext, so the dashboard can name one rather than show a uuid."""

    metacontext_id: str
    content: str
    description: str = ""
    graph: str


class RelationLabelView(BaseModel):
    """One entry in a graph's relationship vocabulary, with what it means here.

    An edge carries its label as a bare string, so without this the dashboard
    can show what a relation is called and nothing about what this graph means
    by it — which is the label record restated for the viewer.
    """

    relation_label_id: str
    name: str
    kind: str
    description: str = ""
    graph: str


class TimelineView(BaseModel):
    """Unified timeline representation for events and snapshots.

    Timepoints travel embedded, matching how they are stored — a timeline is
    one record, and its points are not graph nodes.
    """

    timeline_id: str
    name: str
    description: str = ""
    timepoints: list[TimepointView] = Field(default_factory=list)
    recurrences: list[RecurrenceView] = Field(default_factory=list)
    # The timeline's own "now". None means it follows the wall clock, and the
    # frontend resolves that at render time rather than being handed a stale
    # timestamp from whenever the snapshot was assembled.
    reference_time: datetime | None = None
    created_at: datetime
    graph: str
    metadata: dict[str, Any] = Field(default_factory=dict)


# --- Conversion helpers ---


def node_type_label(node: EpistemicNode) -> str:
    """The `node_type` a viewer is told, shared by every payload that names one
    so the snapshot and the embeddings route cannot disagree about a node."""
    match node:
        case Topic():
            return "topic"
        case Fact():
            return "fact"
        case Inference():
            return "inference"
        case _:
            return "unknown"


def node_to_view(node: EpistemicNode, graph: str) -> NodeView:
    """Convert a storage EpistemicNode to a NodeView for the frontend."""
    return NodeView(
        node_id=node.id,
        node_type=node_type_label(node),
        content=node.content,
        description=node.description if isinstance(node, Topic) else "",
        status=node.status.value,
        source_id=node.source_id,
        extraction_method=node.extraction_method,
        confidence=node.value.confidence,
        retrieved_at=node.value.retrieved_at,
        created_at=node.created_at,
        graph=graph,
        metadata=node.metadata,
    )


def edge_to_view(edge: NodeEdge, graph: str) -> EdgeView:
    """Convert a storage NodeEdge to an EdgeView for the frontend."""
    return EdgeView(
        edge_id=edge.id,
        src_id=edge.src_id,
        dst_id=edge.dst_id,
        edge_type=edge.type.value,
        weight=edge.weight,
        validity=edge.validity,
        created_at=edge.created_at,
        graph=graph,
        metadata=edge.metadata,
        label=edge.label,
    )


def metacontext_to_view(mc: Metacontext, graph: str) -> MetacontextView:
    """Convert a storage Metacontext to a MetacontextView for the frontend."""
    return MetacontextView(
        metacontext_id=mc.id,
        content=mc.content,
        description=mc.description,
        graph=graph,
    )


def relation_label_to_view(label: RelationLabel, graph: str) -> RelationLabelView:
    """Convert a storage RelationLabel to a RelationLabelView for the frontend."""
    return RelationLabelView(
        relation_label_id=label.id,
        name=label.name,
        kind=label.kind,
        description=label.description,
        graph=graph,
    )


def boundary_proposal_to_view(proposal: BoundaryProposal, graph: str) -> BoundaryProposalView:
    """Flatten one proposal for the wire.

    The revised interval travels no further than the server: the panel draws
    where the boundary would fall, and it already holds the period the boundary
    would change.
    """
    return BoundaryProposalView(
        node_id=proposal.node.id,
        source_id=proposal.source_id,
        endpoint="start" if proposal.endpoint == "start" else "end",
        at=proposal.at,
        timeline_id=proposal.timeline_id,
        because_id=proposal.because.id,
        because_source_id=proposal.because_source_id,
        graph=graph,
    )


# How far past the dated points a snapshot looks for the occurrences of a
# calendar rule. A calendar rule has no period to widen by, and a year brings in
# the neighbours of anything yearly or finer, which is every rule in practice.
CALENDAR_WINDOW_PAD = timedelta(days=366)


def _timepoint_to_view(
    timepoint: Timepoint,
    *,
    bounds: Bounds | None = None,
    contradiction_id: str | None = None,
) -> TimepointView:
    return TimepointView(
        timepoint_id=timepoint.id,
        start=timepoint.start,
        end=timepoint.end,
        label=timepoint.label,
        kind=timepoint.kind,
        earliest=None if bounds is None else bounds.earliest,
        latest=None if bounds is None else bounds.latest,
        contested=contradiction_id is not None,
        temporal_contradiction_id=contradiction_id,
        metadata=timepoint.metadata,
    )


def _bounds_for_view(
    timepoint: Timepoint,
    graph: OrderingGraph,
    contested: dict[str, str],
) -> Bounds | None:
    """Bounds for a point that has somewhere to get them from.

    The same three conditions `query_timeline` applies: a dated point needs no
    derived position, a contested one is not entitled to the order that would
    give it one, and a merged point takes no further part in anything.
    """
    if timepoint.start is not None or timepoint.id in contested:
        return None
    if timepoint.id not in graph.points:
        return None
    return bounds_for(graph, timepoint.id)


def _clamp_sub(moment: datetime, pad: timedelta) -> datetime:
    floor = datetime.min.replace(tzinfo=moment.tzinfo)
    try:
        return moment - pad
    except OverflowError:
        return floor


def _clamp_add(moment: datetime, pad: timedelta) -> datetime:
    ceiling = datetime.max.replace(tzinfo=moment.tzinfo)
    try:
        return moment + pad
    except OverflowError:
        return ceiling


def _timeline_moment_span(timeline: Timeline) -> tuple[datetime, datetime] | None:
    """Earliest and latest dated moments on active timepoints, or reference_time."""
    earliest: datetime | None = None
    latest: datetime | None = None
    for point in active_timepoints(timeline):
        for moment in (point.start, point.end):
            if moment is None:
                continue
            if earliest is None or moment < earliest:
                earliest = moment
            if latest is None or moment > latest:
                latest = moment
    if earliest is not None and latest is not None:
        return earliest, latest
    if timeline.reference_time is not None:
        return timeline.reference_time, timeline.reference_time
    return None


def _window_for_span(
    span: tuple[datetime, datetime] | None, recurrence: Recurrence
) -> tuple[datetime, datetime] | None:
    if span is None:
        return None
    earliest, latest = span
    pad = recurrence.rule.period if recurrence.rule.kind == "periodic" else CALENDAR_WINDOW_PAD
    return _clamp_sub(earliest, pad), _clamp_add(latest, pad)


def _recurrence_window(
    timeline: Timeline, recurrence: Recurrence
) -> tuple[datetime, datetime] | None:
    """The window a snapshot enumerates one rule over, or None for no window.

    A snapshot is not a query and nobody named a window, so it takes one from
    the timeline itself: the span of its dated points, widened on each side by
    one period of the rule, so the occurrence either side of the data is drawn
    and the spine visibly carries on past it. A timeline with no dated points
    falls back to its stated present. With neither there is no window, because
    enumerating from the wall clock would put occurrences on the axis at a place
    the graph never said anything about.
    """
    return _window_for_span(_timeline_moment_span(timeline), recurrence)


def _occurrence_to_view(occurrence: Occurrence, materialised_id: str | None) -> OccurrenceView:
    return OccurrenceView(
        occurrence_start=occurrence.occurrence_start,
        start=occurrence.start,
        end=occurrence.end,
        moved_to=occurrence.start if occurrence.moved else None,
        materialised_id=materialised_id,
    )


def _recurrence_to_view(
    timeline: Timeline,
    recurrence: Recurrence,
    span: tuple[datetime, datetime] | None,
) -> RecurrenceView:
    window = _window_for_span(span, recurrence)
    materialised = materialised_ids(timeline, recurrence.id)
    enumerated = (
        occurrences_in_window(
            recurrence,
            window_start=window[0],
            window_end=window[1],
            cap=OCCURRENCE_CAP,
        )
        if window is not None
        else None
    )
    return RecurrenceView(
        recurrence_id=recurrence.id,
        label=recurrence.label,
        rule_kind=recurrence.rule.kind,
        bounds_start=recurrence.bounds.start,
        bounds_end=recurrence.effective_end,
        window_start=None if window is None else window[0],
        window_end=None if window is None else window[1],
        occurrences=[
            _occurrence_to_view(occurrence, materialised.get(occurrence.occurrence_start))
            for occurrence in (enumerated.occurrences if enumerated else [])
        ],
        truncated=enumerated.truncated if enumerated else False,
    )


def timeline_to_view(timeline: Timeline, graph: str) -> TimelineView:
    """Convert a storage Timeline to a TimelineView for the frontend.

    Three things are derived here rather than stored: where the order puts a
    point nobody dated, which points are in a dispute about order, and what a
    recurrence rule produced inside the window `_recurrence_window` chose. All
    three go through the functions `query_timeline` calls, so the panel and the
    tool cannot come to disagree about one point.
    """
    ordering = build_graph(timeline)
    contested = contested_points(timeline)
    span = _timeline_moment_span(timeline)
    return TimelineView(
        timeline_id=timeline.id,
        name=timeline.name,
        description=timeline.description,
        timepoints=[
            _timepoint_to_view(
                tp,
                bounds=_bounds_for_view(tp, ordering, contested),
                contradiction_id=contested.get(tp.id),
            )
            for tp in timeline.timepoints
        ],
        recurrences=[
            _recurrence_to_view(timeline, recurrence, span) for recurrence in timeline.recurrences
        ],
        reference_time=timeline.reference_time,
        created_at=timeline.created_at,
        graph=graph,
        metadata=timeline.metadata,
    )


# --- Base ---


class EventCategory(str, Enum):
    GRAPH = "graph"
    PIPELINE = "pipeline"


class Event(BaseModel):
    """Base event. All events carry a timestamp, category, and graph for routing.

    `graph` is required. The hub delivers an event whose graph is empty to
    every viewer of the session, whatever graph that viewer is open on, so an
    event about one graph that left it out would reach the viewers of every
    other. The pipeline events are the session-wide ones, by the visualiser
    contract, and each declares its empty graph itself.
    """

    timestamp: datetime = Field(default_factory=_now)
    category: EventCategory
    graph: str


# --- Graph events ---
# Emitted by the storage backend when the knowledge graph is mutated.


class NodeStored(Event):
    """A node was created or updated in storage."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["node_stored"] = "node_stored"
    node: NodeView


class NodeStatusChanged(Event):
    """A node's status was updated (e.g., active → corrected).

    `counterpart` is the node that replaced, followed or absorbed this one. It
    is carried here rather than left to the lineage edge that arrives as its own
    `EdgeStored` a moment later, because joining those two by their adjacency in
    the stream breaks as soon as anything interleaves — and "123 superseded by
    124" is the one thing a reader of this event wants to know. `None` where
    nothing superseded the node: archival retires a node for triviality, and
    there is no counterpart to name.
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["node_status_changed"] = "node_status_changed"
    node_id: str
    old_status: str
    new_status: str
    counterpart: str | None = None


class ActionVerb(str, Enum):
    """What one act *did*, in the vocabulary the rest of the system already uses.

    Deliberately **not** a `superseded` verb. The validity model decided that supersession is
    two opposite acts — a correction (the claim was wrong; terminal) and a
    world-change (the claim was right, and the world moved on; reversible) — and
    a log line reading "superseded 123 → 124" flattens exactly the distinction
    the graph records. These names match the terminal statuses and what
    `events_in_window` emits, so the live log and the durable history speak one
    vocabulary (EVENT_LOG.md §11).

    `UNDETERMINED` is the absence of a determination, and it serves two cases
    that share exactly that. The legacy `NodeStatus.SUPERSEDED` is one: rows
    written before the split genuinely do not say which act they were, and
    guessing one would be the lie that model refused to tell. A status this module has
    never heard of is the other. It is not a kind of act, and — since it was
    briefly named `RETIRED` — it deliberately does not claim the node left the
    active set: `ACTIVE → RESTORED` already proves non-retirement statuses flow
    through the same transaction, so the fall-through cannot assume otherwise.

    Recurrence needs no verb of its own. The `recurs` verdict resolves as a
    restore plus a new source edge, which is `RESTORED` with the edge in
    `counts` — recorded so nobody mints a `recurs` verb later and splits the
    vocabulary again.

    **A timeline decision takes no verb from here either.** Ordering a pair of
    points, answering a temporal contradiction, merging two points, and the
    three recurrence decisions are already named by `DecisionKind`, which is
    what the journal records them under, so a timeline act carries that value
    in place of a verb (EVENT_LOG.md §11). Six more members here would be a
    second set of names for six decisions that already have one.
    """

    STORED = "stored"
    CORRECTED = "corrected"
    WORLD_CHANGED = "world_changed"
    MERGED = "merged"
    ARCHIVED = "archived"
    RESTORED = "restored"
    UNDETERMINED = "undetermined"


class GraphActionRecorded(Event):
    """One human-meaningful act, at the transaction boundary that performed it.

    A transaction publishes four or more fine-grained events; the entry a person
    wants to read corresponds to the *transaction*, and no single event
    represents it. Reconstructing one by grouping in the frontend would need a
    correlation id that does not exist, and would guess wrong under concurrency.

    The fine-grained stream is untouched — the graph panel needs it, and nothing
    about it changes. The log consumes only this one.

    `action_id` is monotonic and assigned by the session process that emits the
    act. The hub's `seq` cannot carry this: it is assigned per browser
    connection at send time and resets on reconnect, so it is a drop detector
    rather than a position in a stream (§4.1).

    `summary` is pre-rendered here on purpose. A log line the frontend assembles
    from parts is a second place where the vocabulary of the system gets
    decided, and it would drift from the tool responses that use the same words.
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["graph_action_recorded"] = "graph_action_recorded"
    action_id: str
    # A node act names one of the seven verbs; a timeline decision carries the
    # `DecisionKind` the journal recorded it under. Widened rather than given a
    # second field, because the log filters and renders one word per act and a
    # reader should not have to know which of two fields holds it. The two
    # vocabularies share no value, so what arrives on the wire is unambiguous.
    verb: ActionVerb | DecisionKind
    subjects: list[str]  # node ids, or the timeline a decision was about
    counts: dict[str, int]  # {"edges": 3, "nodes": 1} — what it swept up
    summary: str
    # The agent id the tool named, where it named one. The description digest
    # stays out: the log shows who, and the journal row is where what they
    # claimed to be at the time is recorded.
    judged_by: str | None = None


class AdvisoryRaised(Event):
    """A tool computed a warning, and this says whether the agent was shown it.

    Published from the tool layer rather than from the storage wrapper, the way
    `RetrievalRecorded` is. A warning is computed one layer above storage, a
    single call can produce several acts so there is no one act to hang it on,
    and `reflect` produces warnings with no act at all
    (`EVENT_LOG.md` §12.1).

    **Everything computed is published, muted or not.** The dashboard is where a
    person looks at what the agent was *not* told, so hiding a muted warning
    here would defeat the point of showing warnings at all. `surfaced` says
    whether it reached the agent's response and `notify_user` whether the agent
    was asked to raise it with a person; both follow the same policy the
    response does, so the two cannot disagree.

    `action_id` is this session's stream position, drawn from the sequence the
    acts are numbered in. It is not a link to an act, and no such link exists:
    acts are numbered by the storage wrapper and a tool never sees the number.
    It is what lets the hub's ring replay warnings and acts in arrival order,
    and the log deduplicate a replayed one (§3).
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["advisory_raised"] = "advisory_raised"
    action_id: str
    # The tool the warning came from, without the `epimemer.` prefix, e.g.
    # "record_contradiction". The log line leads with it, because what a warning
    # means depends on what was being attempted.
    tool: str
    kind: AdvisoryKind
    # The advisory's own sentence, word for word. Rendered where the advisory is
    # raised, so the dashboard and the agent read the same words.
    message: str
    subjects: list[str] = Field(default_factory=list)
    detail: dict = Field(default_factory=dict)
    # What the policy in force says about this kind on this graph.
    action: AdvisoryAction
    surfaced: bool
    notify_user: bool
    # The agent id the call named, as acts carry it. None where a graph
    # requires no judge.
    judged_by: str | None = None


class RetrievalRecorded(Event):
    """A tool answered, and this is what it handed the agent.

    `record` is a serialized `mcp.retrieval_records.RetrievalRecord`, carried as
    a plain dict on purpose: the visualization layer is below the MCP layer and
    must not import it back. The hub treats it opaquely, and only the frontend
    reads its fields.

    The **payload guard is at both ends**, not here: on a non-loopback viz
    host the session publishes a structural-metadata-only record, so query
    text and response payloads never leave the process by this route, and a
    hub on a non-loopback bind cuts every record it takes in the same way,
    whatever the session sent (`RETRIEVAL_PROVENANCE.md` §3.2).
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["retrieval_recorded"] = "retrieval_recorded"
    record: dict


class EdgeStored(Event):
    """An edge was created between two nodes."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["edge_stored"] = "edge_stored"
    edge: EdgeView


class TimelineStored(Event):
    """A timeline was created or updated.

    One event carrying the whole timeline rather than separate created/appended
    events: a timeline is stored whole, by `store_timeline` and by every
    transaction that writes one, so adding a timepoint re-stores the timeline
    and telling creation from extension would mean reading before every write to
    learn something the viewer can see for itself. Timelines are small; sending
    the current state is cheaper and cannot drift from storage.
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["timeline_stored"] = "timeline_stored"
    timeline: TimelineView


class EmbeddingStored(Event):
    """An embedding was stored (we don't send the vector, just the association)."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["embedding_stored"] = "embedding_stored"
    item_id: str
    model_id: str
    dimensions: int  # len(vector) — useful for UI without sending the full vector


class DocumentStored(Event):
    """A raw document was ingested."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["document_stored"] = "document_stored"
    document_id: str
    content_preview: str  # first ~200 chars
    metadata: dict[str, Any] = Field(default_factory=dict)


class SegmentStored(Event):
    """A segment was created from a document."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["segment_stored"] = "segment_stored"
    segment_id: str
    source_id: str  # document id
    text_preview: str  # first ~200 chars
    span_start: int
    span_end: int


# --- Pipeline events ---
# Emitted during Petri net execution to show process state. A run belongs to the
# session rather than to a graph, so each carries an empty `graph` and the hub
# delivers it to every viewer of the session.


class PipelineTopologyEdge(BaseModel):
    """An edge in the Petri net topology (place→transition or transition→place)."""

    source: str  # place or transition name
    target: str  # place or transition name
    label: str | None = None  # argument name for input edges


class PipelineStarted(Event):
    """A pipeline execution has begun, including full topology for rendering."""

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["pipeline_started"] = "pipeline_started"
    pipeline_name: str
    place_names: list[str]  # all places in the net
    transition_names: list[str]  # all transitions in the net
    edges: list[PipelineTopologyEdge] = Field(default_factory=list)


class TransitionFired(Event):
    """A transition fired, taking tokens from `input_places`.

    A net run sends this as the transition goes in flight, before its body
    runs. `input_places` lists the places declared by its input arcs.
    A phase pipeline sends it as the phase starts.
    """

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["transition_fired"] = "transition_fired"
    pipeline_name: str
    transition_name: str
    input_places: list[str]  # places that provided tokens


class TransitionCompleted(Event):
    """A transition has finished executing and produced output."""

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["transition_completed"] = "transition_completed"
    pipeline_name: str
    transition_name: str
    output_places: list[str]  # places that received tokens
    duration_ms: float  # wall time of the transition's body


class TokensUpdated(Event):
    """Token counts changed in one or more places (batch update)."""

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["tokens_updated"] = "tokens_updated"
    pipeline_name: str
    place_token_counts: dict[str, int]  # place_name → current token count


class PipelineCompleted(Event):
    """A pipeline execution has finished successfully."""

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["pipeline_completed"] = "pipeline_completed"
    pipeline_name: str
    transitions_fired: int
    duration_ms: float


class PipelineFailed(Event):
    """A pipeline execution ended by raising: terminal, like PipelineCompleted.

    Kept distinct from `PipelineCompleted` so a consumer can clear the "running"
    state *and* surface the error, rather than mistaking a failure for a success.
    `transition_name` names the transition that raised, when the failure came
    from one. `transitions_fired` counts the firings that completed, so the
    raising one is excluded.
    """

    graph: str = ""
    category: Literal[EventCategory.PIPELINE] = EventCategory.PIPELINE
    event_type: Literal["pipeline_failed"] = "pipeline_failed"
    pipeline_name: str
    error: str
    transition_name: str | None = None
    transitions_fired: int
    duration_ms: float


# --- System events ---
# Emitted on graph management operations.


class GraphSwitched(Event):
    """The MCP active graph was changed."""

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["graph_switched"] = "graph_switched"
    previous_graph: str
    new_graph: str


class ReflectCounterUpdated(Event):
    """The graph's reflection pressure changed — its count or its threshold.

    Carries `suggested` rather than leaving the viewer to compare, so the
    boundary rule (inclusive) lives in one place and a badge cannot disagree
    with what `store_decomposition` tells the agent.
    """

    category: Literal[EventCategory.GRAPH] = EventCategory.GRAPH
    event_type: Literal["reflect_counter_updated"] = "reflect_counter_updated"
    count: int
    threshold: int
    suggested: bool


# --- Union of all concrete event types ---

GraphEvent = (
    NodeStored
    | NodeStatusChanged
    | GraphActionRecorded
    | AdvisoryRaised
    | RetrievalRecorded
    | EdgeStored
    | TimelineStored
    | EmbeddingStored
    | DocumentStored
    | SegmentStored
    | GraphSwitched
    | ReflectCounterUpdated
)
PipelineEvent = (
    PipelineStarted
    | TransitionFired
    | TransitionCompleted
    | TokensUpdated
    | PipelineCompleted
    | PipelineFailed
)

AnyEvent = GraphEvent | PipelineEvent
